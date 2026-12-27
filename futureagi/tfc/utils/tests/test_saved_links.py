"""Saved links that name the store uploads have moved from."""

import json
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from agentic_eval.core.llm.judge_text_sanitizer import sanitize_judge_messages
from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.llm_payloads import detect_and_build_media_blocks
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from tfc import asgi_startup
from tfc.middleware.saved_links_asgi import _COLLECT_MAX_BYTES, SavedLinksApp
from tfc.utils import private_storage, storage_client
from tfc.utils.ssrf_guard import safe_fetch
from tfc.utils.storage_config import StorageConfigurationError, rewrites_old_links

pytestmark = pytest.mark.unit

BUCKET = "uploads"
KEY = "tempcust/org-1/photo.png"
S3 = "https://uploads.s3.us-east-2.amazonaws.com/"
GCS = "https://storage.googleapis.com/uploads/"
SIGNATURE = "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=abc"
DIRECTIONS = [("gcs", S3, GCS), ("s3", GCS, S3)]


@pytest.fixture
def use(monkeypatch, settings):
    settings.UPLOAD_BUCKET_NAME = BUCKET
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")

    def _use(backend, value="true"):
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", backend)
        monkeypatch.setenv("STORAGE_REWRITE_OLD_LINKS", value)

    return _use


# --- The setting ----------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "false", " False "])
def test_the_setting_is_off_unless_true(use, monkeypatch, value):
    use("gcs", value or "")
    if value is None:
        monkeypatch.delenv("STORAGE_REWRITE_OLD_LINKS")
    text = f"see {S3}{KEY}"

    assert storage_client.relink_saved_urls(text) is text
    assert storage_client.server_reachable_url(S3 + KEY) == S3 + KEY


@pytest.mark.parametrize(("backend", "value"), [("minio", "true"), ("gcs", "yes")])
def test_a_setting_that_cannot_be_used_stops_the_start(use, backend, value):
    use(backend, value)

    with pytest.raises(StorageConfigurationError, match="STORAGE_REWRITE_OLD_LINKS"):
        private_storage.check_private_storage_on_startup()


def test_minio_starts_with_the_setting_off():
    assert not rewrites_old_links("minio", environ={})


# --- The rewrite ----------------------------------------------------------------


@pytest.mark.parametrize(("backend", "old", "new"), DIRECTIONS)
def test_a_link_to_the_other_store_names_the_current_one(use, backend, old, new):
    use(backend)
    row = {"a": old + KEY, "b": f"![x]({old}{KEY}) and {new}{KEY}", "c": 1}
    nested = json.dumps({"raw": json.dumps(row)})
    csv = f'1,{old}{KEY},{old}images/a b.png\r\n2,"{old}{KEY}"\r\n'

    for text in (old + KEY, json.dumps(row), nested, csv):
        expected = text.replace(old, new)
        assert storage_client.relink_saved_urls(text) == expected
        assert storage_client.relink_saved_urls(text.encode()) == expected.encode()


@pytest.mark.parametrize("slash", [r"\/", r"\\\/"])
@pytest.mark.parametrize(("backend", "old", "new"), DIRECTIONS)
def test_escaped_slashes_stay_escaped(use, backend, old, new, slash):
    use(backend)

    def escaped(url):
        return f'{{"a":"{url}"}}'.replace("/", slash)

    relinked = storage_client.relink_saved_urls(escaped(old + KEY))
    assert relinked == escaped(new + KEY)
    signed = escaped(old + KEY + SIGNATURE)
    assert storage_client.relink_saved_urls(signed) == signed


@pytest.mark.parametrize(
    "url",
    [
        S3 + KEY + SIGNATURE,
        f"https://uploads-private.s3.us-east-2.amazonaws.com/{KEY}",
        f"https://other-uploads.s3.us-east-2.amazonaws.com/{KEY}",
        f"https://uploads.s3.us-east-2.amazonaws.com.example.com/{KEY}",
        f"https://uploads.s3.example.com/{KEY}",
        GCS + KEY,
    ],
)
def test_other_links_are_left_alone_on_gcs(use, url):
    use("gcs")
    assert storage_client.relink_saved_urls(f'{{"a": "{url}"}}') == f'{{"a": "{url}"}}'


@pytest.mark.parametrize(
    "url",
    [
        GCS + KEY + "?X-Goog-Signature=abc",
        f"https://storage.googleapis.com/uploads-private/{KEY}",
        f"https://storage.googleapis.com/other/uploads/{KEY}",
        S3 + KEY,
    ],
)
def test_other_links_are_left_alone_on_s3(use, url):
    use("s3")
    assert storage_client.relink_saved_urls(f'{{"a": "{url}"}}') == f'{{"a": "{url}"}}'


@pytest.mark.parametrize("backend", ["gcs", "s3"])
def test_a_bucket_name_may_start_with_a_digit(use, settings, backend):
    use(backend)
    settings.UPLOAD_BUCKET_NAME = "3d.files"
    on_s3 = "https://3d.files.s3.eu-west-1.amazonaws.com/images/a.png"
    on_gcs = "https://storage.googleapis.com/3d.files/images/a.png"
    old, new = (on_s3, on_gcs) if backend == "gcs" else (on_gcs, on_s3)

    relinked = storage_client.relink_saved_urls(old)

    assert relinked == new.replace("eu-west-1", "us-east-2")


@pytest.mark.parametrize(
    "key",
    [
        "datasets/org-1/rows.csv",
        "knowledge-base/kb-1/file.pdf",
        "compare/a.json",
        "images-old/a.png",
        "other/images/a.png",
        "a.png",
        "",
    ],
)
@pytest.mark.parametrize("slash", ["/", r"\/"])
@pytest.mark.parametrize(("backend", "old", "new"), DIRECTIONS)
def test_links_to_other_folders_are_left_alone(use, backend, old, new, slash, key):
    use(backend)
    text = f'{{"a": "{old}{key}"}}'.replace("/", slash)
    assert storage_client.relink_saved_urls(text) == text
    assert storage_client.relink_saved_urls(text.encode()) == text.encode()


def test_a_question_mark_that_starts_no_query_is_text(use):
    use("gcs")
    text = f"Is it {S3}{KEY}? Yes."
    assert storage_client.relink_saved_urls(text) == f"Is it {GCS}{KEY}? Yes."


def test_nested_values_are_copied_only_where_they_change(use):
    use("gcs")
    kept = {"role": "system", "content": "hi"}
    messages = [
        kept,
        {"role": "user", "content": [{"type": "image_url", "image_url": S3 + KEY}]},
    ]

    relinked = storage_client.relink_saved_urls_in(messages)

    assert relinked[1]["content"][0]["image_url"] == GCS + KEY
    assert messages[1]["content"][0]["image_url"] == S3 + KEY
    assert relinked[0] is kept


# --- Server-side readers and model providers --------------------------------------


@pytest.mark.parametrize(
    ("path", "limits", "host"),
    [
        (KEY, {}, "storage.googleapis.com"),
        (KEY + SIGNATURE, {}, "uploads.s3.us-east-2.amazonaws.com"),
        # A caller that names what may be fetched gets exactly that.
        (
            KEY,
            {"allowed_hosts": {"uploads.s3.us-east-2.amazonaws.com"}},
            "uploads.s3.us-east-2.amazonaws.com",
        ),
        (KEY, {"allowed_urls": {S3 + KEY}}, "uploads.s3.us-east-2.amazonaws.com"),
    ],
)
def test_a_download_goes_to_the_current_store(use, path, limits, host):
    use("gcs")
    upstream = SimpleNamespace(
        status=200,
        headers={},
        stream=lambda size: iter([b"data"]),
        close=lambda: None,
        release_conn=lambda: None,
    )
    with (
        patch("tfc.utils.ssrf_guard._resolve_pinned_ip", return_value="203.0.113.10"),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        open_pool.return_value.request.return_value = upstream
        safe_fetch(S3 + path, method="GET", **limits)

    assert open_pool.call_args.args[2] == host


def test_a_link_given_to_a_worker_names_the_current_store(use):
    use("gcs")
    assert storage_client.server_reachable_url(S3 + KEY) == GCS + KEY


def test_file_links_of_an_eval_name_the_current_store(use):
    use("gcs")

    blocks, _ = detect_and_build_media_blocks({}, [], image_urls=[S3 + KEY])

    assert blocks == [{"type": "image_url", "image_url": {"url": GCS + KEY}}]


@pytest.mark.parametrize(
    "module",
    [
        "agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.file_processor",
        "ee.evals.llm.custom_prompt_evaluator.file_processor",
    ],
)
def test_files_of_a_custom_eval_name_the_current_store(use, module):
    file_processor = pytest.importorskip(module)
    use("gcs")

    content = file_processor.process_file_urls([S3 + KEY])

    assert content["image_blocks"][0]["image_url"]["url"] == GCS + KEY


def _question(url):
    return [
        {
            "role": "user",
            "content": [{"type": "image_url", "image_url": {"url": url}}],
        }
    ]


def test_a_prompt_run_is_sent_the_current_link(use):
    use("gcs")

    run = RunPrompt(
        model="gpt-4o",
        messages=_question(S3 + KEY),
        organization_id="org-1",
        output_format="text",
        temperature=0.0,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        max_tokens=100,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        tools=None,
    )

    assert run.messages == _question(GCS + KEY)


@pytest.fixture
def direct_llm(use, monkeypatch):
    """A client that calls its provider without the model library."""
    use("gcs")
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    llm = LLM(provider="xai", model_name="grok-4", api_key="test-key")
    monkeypatch.setattr(llm, "_record_call", lambda *args, **kwargs: None)
    return llm


def _answering(create):
    completions = SimpleNamespace(create=create)
    return SimpleNamespace(chat=SimpleNamespace(completions=completions))


_CHOICE = SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")
_ANSWER = SimpleNamespace(choices=[_CHOICE])


def test_a_direct_model_call_is_sent_the_current_link(direct_llm):
    create = Mock(return_value=_ANSWER)
    direct_llm.llm_client = _answering(create)

    assert direct_llm._get_completion_content(_question(S3 + KEY)) == "ok"
    assert create.call_args.kwargs["messages"] == _question(GCS + KEY)


async def test_a_direct_async_model_call_is_sent_the_current_link(direct_llm):
    create = AsyncMock(return_value=_ANSWER)
    direct_llm.llm_client_async = _answering(create)

    answer = await direct_llm._get_completion_content_async(_question(S3 + KEY))

    assert answer == "ok"
    assert create.call_args.kwargs["messages"] == _question(GCS + KEY)


def test_a_model_call_through_the_gateway_is_sent_the_current_link(
    direct_llm, monkeypatch
):
    gateway = Mock(return_value="ok")
    monkeypatch.setattr(direct_llm, "_call_llm_through_gateway", gateway)
    direct_llm.api_key = None

    assert direct_llm.call_llm(_question(S3 + KEY), "xai") == "ok"
    assert gateway.call_args.args[0] == _question(GCS + KEY)


def test_a_judge_is_sent_the_current_link_of_an_image(use):
    use("gcs")
    block = {"type": "image_url", "image_url": {"url": S3 + KEY}}

    sent = sanitize_judge_messages([{"role": "user", "content": [block]}])

    assert sent[0]["content"][0]["image_url"]["url"] == GCS + KEY
    assert block["image_url"]["url"] == S3 + KEY


# --- What the app sends -----------------------------------------------------------


async def _run(messages, kind="http"):
    """What reaches the server when the app sends ``messages``."""
    sent = []

    async def app(scope, receive, send):
        for message in messages:
            await send(message)

    async def send(message):
        sent.append(message)

    await SavedLinksApp(app)({"type": kind}, None, send)
    return sent


def _response(chunks, content_type=b"application/json", length=None, headers=()):
    start_headers = [(b"Content-Type", content_type), *headers]
    if length is not None:
        start_headers.append((b"Content-Length", str(length).encode()))
    start = {"type": "http.response.start", "status": 200, "headers": start_headers}
    last = len(chunks) - 1
    return [
        start,
        *(
            {"type": "http.response.body", "body": chunk, "more_body": index < last}
            for index, chunk in enumerate(chunks)
        ),
    ]


def _body(sent):
    return b"".join(message.get("body", b"") for message in sent[1:])


def _headers(sent):
    return {name.lower(): value for name, value in sent[0]["headers"]}


@pytest.mark.parametrize("pieces", [1, 3])
async def test_a_body_of_known_length_gets_its_new_length(use, pieces):
    use("gcs")
    body = json.dumps({"rows": [S3 + KEY] * 5}).encode()
    size = len(body) // pieces + 1
    chunks = [body[at : at + size] for at in range(0, len(body), size)]

    sent = await _run(_response(chunks, length=len(body)))

    expected = body.replace(S3.encode(), GCS.encode())
    assert _body(sent) == expected
    assert _headers(sent)[b"content-length"] == str(len(expected)).encode()


async def test_a_body_cut_short_still_misses_its_length(use):
    use("gcs")
    body = (S3 + KEY).encode()

    sent = await _run(_response([body], length=len(body) + 10))

    assert int(_headers(sent)[b"content-length"]) == len(_body(sent)) + 10


async def test_a_long_body_is_streamed_without_a_length(use):
    use("gcs")
    row = f"1,{S3}{KEY}\r\n".encode()
    filler = b"x," * 1000 + b"\r\n"

    sent = await _run(
        _response([row, filler, row], b"text/csv", length=_COLLECT_MAX_BYTES + 1)
    )

    assert b"content-length" not in _headers(sent)
    assert _body(sent) == (row + filler + row).replace(S3.encode(), GCS.encode())


@pytest.mark.parametrize("declared", ["right", "too short"])
async def test_a_file_sent_in_small_pieces_is_rewritten(use, declared):
    # As Django sends a file: 4096 bytes at a time, with its length.
    use("gcs")
    row = f"1,{S3}{KEY}\r\n".encode()
    whole = declared == "right"
    size = 3 * 1024 * 1024 if whole else _COLLECT_MAX_BYTES + 100_000
    body = row * (size // len(row))
    chunks = [body[at : at + 4096] for at in range(0, len(body), 4096)]
    length = len(body) if whole else _COLLECT_MAX_BYTES

    sent = await _run(_response(chunks, b"text/csv", length=length))

    expected = body.replace(S3.encode(), GCS.encode())
    assert _body(sent) == expected
    assert _headers(sent).get(b"content-length") == (
        str(len(expected)).encode() if whole else None
    )


async def test_an_empty_last_message_sends_what_was_held(use):
    use("gcs")
    start, piece = _response([(S3 + KEY).encode()], b"text/csv")
    end = {"type": "http.response.body"}

    sent = await _run([start, {**piece, "more_body": True}, end])

    assert _body(sent) == (GCS + KEY).encode()
    assert not sent[-1].get("more_body", False)


@pytest.mark.parametrize(("backend", "old", "new"), DIRECTIONS)
async def test_a_link_split_anywhere_in_a_stream_is_found(use, backend, old, new):
    use(backend)
    body = f'1,{old}{KEY}\r\n2,"{old}{KEY}{SIGNATURE}",{old}{KEY}'.encode()
    expected = storage_client.relink_saved_urls(body)
    assert expected.count(new.encode()) == 2
    assert expected.count(old.encode()) == 1

    for cut in range(1, len(body)):
        sent = await _run(_response([body[:cut], body[cut:]], b"text/csv"))
        assert _body(sent) == expected, cut
    one_by_one = [body[at : at + 1] for at in range(len(body))]
    assert _body(await _run(_response(one_by_one, b"text/csv"))) == expected


async def test_an_event_goes_out_as_soon_as_it_is_sent(use):
    use("gcs")
    events = [f'data: {{"url": "{S3}{KEY}"}}\n\n'.encode(), b"data: [DONE]\n\n"]

    sent = await _run(_response(events, b"text/event-stream; charset=utf-8"))

    assert [message["body"] for message in sent[1:]] == [
        events[0].replace(S3.encode(), GCS.encode()),
        events[1],
    ]


async def test_a_run_without_an_end_is_not_held_for_ever(use):
    use("gcs")
    chunk = b"https://example.com/" + b"a" * 3000

    sent = await _run(_response([chunk] * 10, b"text/plain"))

    assert _body(sent) == chunk * 10
    assert len(sent) > 3


@pytest.mark.parametrize(
    ("content_type", "headers"),
    [
        (b"image/png", ()),
        (b"application/zip", ()),
        (b"application/json", ((b"Content-Encoding", b"gzip"),)),
        (b"text/plain", ((b"Content-Range", b"bytes 0-9/100"),)),
        (b"application/json", ((b"ETag", b'"digest"'),)),
        (b"text/plain", ((b"Cache-Control", b"private, no-store, no-transform"),)),
    ],
)
async def test_other_bodies_pass_untouched(use, content_type, headers):
    use("gcs")
    body = (S3 + KEY).encode()
    messages = _response([body], content_type, len(body), headers)

    assert await _run(messages) == messages


async def test_a_body_without_such_a_link_is_sent_as_it_was(use):
    use("gcs")
    messages = _response([b'{"a": 1}'], length=8)

    assert await _run(messages) == messages


@pytest.mark.parametrize("kind", ["http", "websocket"])
async def test_nothing_is_wrapped_when_the_setting_is_off(use, kind):
    use("gcs", "false")
    received = []

    async def app(scope, receive, send):
        received.append(send)

    async def send(message):
        raise AssertionError(message)

    await SavedLinksApp(app)({"type": kind}, None, send)
    assert received == [send]


async def test_socket_frames_are_rewritten(use):
    use("gcs")
    messages = [
        {"type": "websocket.accept"},
        {"type": "websocket.send", "text": json.dumps({"cell": S3 + KEY})},
        {"type": "websocket.send", "bytes": (S3 + KEY).encode()},
        {"type": "websocket.close", "code": 1000},
    ]

    sent = await _run(messages, "websocket")

    assert json.loads(sent[1]["text"]) == {"cell": GCS + KEY}
    assert [sent[0], *sent[2:]] == [messages[0], *messages[2:]]


@pytest.mark.parametrize("path", ["/api/rows/", "/mcp"])
async def test_the_server_application_rewrites_what_it_sends(use, monkeypatch, path):
    use("gcs")
    body = json.dumps({"cell": S3 + KEY}).encode()

    async def inner(scope, receive, send):
        for message in _response([body], length=len(body)):
            await send(message)

    monkeypatch.setattr("tfc.telemetry.init_telemetry", lambda *, component: None)
    monkeypatch.setattr("django.core.asgi.get_asgi_application", lambda: inner)
    monkeypatch.setattr(asgi_startup, "warm_http_urlconf", lambda: 0)
    monkeypatch.setattr(asgi_startup, "warm_migration_modules", lambda: 0)
    asgi_file = Path(asgi_startup.__file__).with_name("asgi.py")
    application = runpy.run_path(str(asgi_file))["application"]
    # The functions of the module look each other up here.
    application.__globals__["_get_mcp_app"] = lambda: inner
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": path, "headers": []}
    await application(scope, receive, send)

    assert json.loads(_body(sent)) == {"cell": GCS + KEY}
    assert int(_headers(sent)[b"content-length"]) == len(_body(sent))
