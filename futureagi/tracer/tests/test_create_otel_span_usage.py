"""What a request to create_otel_span is billed for.

The bytes of the request are the measure. Media sent inline is part of them, so
storing it as a file counts nothing more; media fetched from a URL is not, and
is counted by itself. Only spans that were stored are billed.
"""

import base64
import concurrent.futures
import json
import uuid
from unittest import mock

import pytest

pytest.importorskip("ee.usage.schemas.event_types")
from django.db import transaction

from ee.usage.schemas.event_types import BillingEventType
from tfc.utils import storage
from tracer.models.observation_span import ObservationSpan
from tracer.tests.test_span_dual_write import (
    SINGLE_SPAN_INGEST,
    _InlinePool,
    _root_span,
)
from tracer.utils import create_otel_span as otel_module
from tracer.utils.otel import process_attributes

ORG = "33333333-3333-4333-8333-333333333333"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAA"
    "AABJRU5ErkJggg=="
)
SOUND = b"synthetic audio"
VIDEO = b"synthetic video"
MEDIA = "gen_ai.input.messages.0.message_content."


def _uri(mime, data):
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


@pytest.fixture
def events(monkeypatch):
    """The usage events of an organization that is billed by stored bytes."""
    seen: list = []
    fetched = mock.Mock(content=VIDEO, headers={"Content-Type": "video/mp4"})
    monkeypatch.setattr("ee.usage.services.emitter.emit", seen.append)
    monkeypatch.setattr("ee.usage.deployment.DeploymentMode.is_oss", lambda: False)
    monkeypatch.setattr(
        "tracer.utils.usage_emit._tracing_billing_mode", lambda _org: "storage"
    )
    with (
        mock.patch.object(storage, "get_storage_client", return_value=mock.Mock()),
        mock.patch.object(storage, "ensure_bucket"),
        mock.patch.object(storage, "get_object_url", return_value="https://s.test/1"),
        mock.patch.object(storage, "is_valid_url", lambda url: url.startswith("http")),
        mock.patch.object(storage, "download_image_from_url", return_value=PNG),
        mock.patch.object(storage, "download_audio_from_url", return_value=SOUND),
        mock.patch.object(storage, "_ssrf_safe_get", return_value=fetched),
        mock.patch.object(storage, "extract_video_thumbnail", return_value=b"picture"),
        mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool),
    ):
        yield seen


def _post(client, spans):
    """The answer to the spans, and the length of the body they were sent in."""
    body = json.dumps(spans).encode()
    response = client.post(SINGLE_SPAN_INGEST, body, content_type="application/json")
    return response, len(body)


def _with_attributes(project, **attributes):
    span = _root_span(project)
    span["attributes"].update(attributes)
    return span


@pytest.mark.parametrize(
    "key, inline",
    [
        ("image", _uri("image/png", PNG)),
        ("audio", _uri("audio/mp3", SOUND)),
        ("audio", str({"bytes": SOUND})),
        ("video", _uri("video/mp4", VIDEO)),
    ],
    ids=["image", "audio", "audio-in-a-dict", "video"],
)
def test_inline_media_is_stored_without_an_event_of_its_own(events, key, inline):
    with mock.patch.object(storage, "detect_audio_format", return_value="mp3"):
        result = process_attributes({MEDIA + key: inline}, org_id=ORG)

    assert result[MEDIA + key] == "https://s.test/1"
    assert events == []
    # The stored object still names its owner.
    puts = storage.get_storage_client.return_value.put_object.call_args_list
    assert puts
    assert all(put.kwargs["object_name"].startswith(f"tempcust/{ORG}/") for put in puts)


@pytest.mark.parametrize(
    "key, size",
    [
        ("image", len(PNG)),
        ("audio", len(SOUND)),
        ("video", len(VIDEO) + len(b"picture")),
    ],
)
def test_media_fetched_from_a_url_is_counted(events, key, size):
    process_attributes({MEDIA + key: "https://media.test/1"}, org_id=ORG)

    [event] = events
    assert (event.event_type, event.amount) == (BillingEventType.OBSERVE_ADD, size)


def test_uploads_of_other_callers_are_counted_as_before(events):
    storage.upload_image_to_s3(_uri("image/png", PNG), org_id=ORG)
    storage.upload_audio_to_s3(_uri("audio/mp3", SOUND), org_id=ORG)
    storage.upload_video_to_s3(VIDEO, org_id=ORG)

    assert [event.amount for event in events] == [len(PNG), len(SOUND), len(VIDEO)]


@pytest.mark.django_db
def test_a_span_with_an_inline_image_is_billed_for_its_request_only(
    trace_write_client, observe_project, events
):
    span = _with_attributes(
        observe_project, **{MEDIA + "image": _uri("image/png", PNG)}
    )
    response, size = _post(trace_write_client, [span])

    assert response.status_code == 201, response.content
    assert [event.amount for event in events] == [size]


@pytest.mark.django_db
def test_a_span_with_an_image_from_a_url_is_billed_for_both(
    trace_write_client, observe_project, events
):
    span = _with_attributes(
        observe_project, **{MEDIA + "image": "https://media.test/1.png"}
    )
    response, size = _post(trace_write_client, [span])

    assert response.status_code == 201, response.content
    assert sorted(event.amount for event in events) == sorted([len(PNG), size])


@pytest.mark.django_db
def test_a_refused_request_bills_nothing(trace_write_client, observe_project, events):
    image = _with_attributes(
        observe_project, **{MEDIA + "image": _uri("image/png", PNG)}
    )
    unreadable = {**_root_span(observe_project), "latency": "soon"}
    for _ in range(2):
        response, _size = _post(trace_write_client, [image, unreadable])
        assert response.status_code == 400, response.content

    assert not ObservationSpan.objects.filter(project=observe_project).exists()
    assert events == []


@pytest.mark.django_db
def test_a_request_stored_in_two_sends_is_billed_once(
    trace_write_client, observe_project, events, monkeypatch
):
    spans = [
        _with_attributes(observe_project, note="x" * length)
        for length in (10, 4000, 500)
    ]
    failing = {str(uuid.UUID(spans[1]["trace_id"]))}
    store = otel_module._store_otel_span

    def store_or_fail(parsed_data, organization_id, span_rows=None):
        # A savepoint: a span that is stored already ends only its own insert.
        with transaction.atomic():
            if str(uuid.UUID(str(parsed_data["trace"]))) in failing:
                raise RuntimeError("store failed")
            return store(parsed_data, organization_id, span_rows)

    monkeypatch.setattr(otel_module, "_store_otel_span", store_or_fail)

    response, size = _post(trace_write_client, spans)
    assert response.status_code == 500, response.content
    [first] = events
    sizes = [len(json.dumps(span)) for span in spans]
    assert first.amount == size * (sizes[0] + sizes[2]) // sum(sizes)
    assert first.properties["units"] == 4  # two traces and their two spans

    failing.clear()
    _post(trace_write_client, spans)
    assert ObservationSpan.objects.filter(project=observe_project).count() == 3
    # Each share is rounded down.
    assert size - 1 <= sum(event.amount for event in events) <= size

    # Nothing is left to store, so nothing is left to bill.
    _post(trace_write_client, spans)
    assert len(events) == 2


@pytest.mark.django_db
def test_a_request_that_is_rolled_back_bills_nothing(
    trace_write_client, observe_project, events, monkeypatch
):
    from tracer.views import observation_span as ingest

    prepare = ingest.prepare_otel_span
    monkeypatch.setattr(
        ingest,
        "prepare_otel_span",
        lambda *args, **options: {**prepare(*args, **options), "changed_pk": True},
    )
    store = otel_module._store_otel_span
    calls: list[int] = []

    def store_then_fail(*args):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("store failed")
        return store(*args)

    monkeypatch.setattr(otel_module, "_store_otel_span", store_then_fail)
    response, _size = _post(
        trace_write_client, [_root_span(observe_project) for _ in range(2)]
    )

    assert response.status_code == 500, response.content
    assert not ObservationSpan.objects.filter(project=observe_project).exists()
    assert events == []
