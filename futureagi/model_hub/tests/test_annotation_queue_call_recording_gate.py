"""Annotation queues serve a simulation call as the call detail serves it.

A queue item that names a simulation call is served (its content, annotate-
detail with its preview, the item list's preview, the queue export, the
dataset export and the export field listing) without the call's recordings,
and with no URL at all, where the call's run keeps none. Where the run keeps
them, or no environment owns it, the item is served as it is. A read that
reaches no verdict serves nothing on the single-item read, annotate-detail
and the queue export; the item list, the field listing and the dataset
export serve the item withheld. The text served beside the item (its evals,
the notes and text values of its scores, its item notes and review notes) is
served as its content is.

The run's level is read from a harness job that owns its run test, as the
call detail reads it, so the at-once lookup a page or an export primes is the
one that answers.
"""

from __future__ import annotations

import json
import uuid

import pytest
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueLabel,
    QueueItem,
    QueueItemNote,
)
from model_hub.models.choices import QueueItemSourceType, QueueItemStatus
from model_hub.models.develop_dataset import Cell
from model_hub.models.score import Score
from model_hub.tests.test_annotation_advanced_api import (
    QUEUE_URL,
    _create_label,
    _create_queue,
)
from model_hub.tests.test_eval_playground_call_recording_gate import (
    ALL_RECORDING_URLS,
    METADATA_RECORDING_URLS,
    NO_RECORDING_LEVELS,
    PROVIDER_RECORDING_URLS,
    RECORDING_LEVELS,
    RECORDING_URL,
    STEREO_URL,
)
from model_hub.utils import annotation_queue_helpers as helpers
from model_hub.utils.annotation_queue_helpers import (
    SourceRecordingGate,
    SourceRecordingsUnavailable,
)
from simulate.models.test_execution import CallExecution, CallTranscript
from simulate.tests.test_call_recording_read_paths import (
    _harness_job_queries,
    _own,
    _voice_run,
)

pytestmark = pytest.mark.django_db

# The levels a call is served as it is at: those of an environment that keeps
# recordings, and a run no environment owns (``None``).
KEPT_LEVELS = (None, *RECORDING_LEVELS)
# Each level, with whether a call of a run at it is served as it is.
LEVEL_VERDICTS = [
    (level, level in KEPT_LEVELS) for level in (*NO_RECORDING_LEVELS, *KEPT_LEVELS)
]
SURFACES = ("content", "export", "detail")
# An ordinary URL the call's transcript and summary quote, and the one its
# provider data holds that names no recording.
ORDINARY_URL = "https://docs.example.test/booking-guide"
WEB_CALL_URL = "https://provider.example.test/web-call"
TRANSCRIPT_WORDS = "Please replay the booking"
SUMMARY_WORDS = "Caller booked a table"
EVAL_WORDS = "Listened to the call"
ANNOTATION_WORDS = "Checked"
PROVIDER_RECORDING_FIELD = "attr:provider_call_data.vapi.recording.combined"


def _seed(auth_client, organization, workspace, level, *, name="Call queue"):
    """A queue with one item naming a call of a run owned at ``level`` (by no
    environment for ``None``).

    The call's transcript quotes its recording and an ordinary URL, its
    summary its stereo recording and the ordinary URL, and its eval reason its
    recording. Returns the queue and the item, read afresh.
    """
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    CallExecution._base_manager.filter(pk=call.pk).update(
        call_summary=f"{SUMMARY_WORDS}; stereo at {STEREO_URL}, see {ORDINARY_URL}",
        eval_outputs={
            "judge-1": {
                "name": "judge",
                "output": "Passed",
                "reason": f"{EVAL_WORDS} at {RECORDING_URL}",
            }
        },
    )
    CallTranscript.objects.create(
        call_execution=call,
        speaker_role=CallTranscript.SpeakerRole.USER,
        content=f"{TRANSCRIPT_WORDS} from {RECORDING_URL} or read {ORDINARY_URL}",
        start_time_ms=0,
    )
    queue = AnnotationQueue.objects.get(pk=_create_queue(auth_client, name=name))
    item = QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.CALL_EXECUTION.value,
        call_execution=call,
        organization=organization,
        workspace=workspace,
        status=QueueItemStatus.PENDING.value,
    )
    return queue, QueueItem.no_workspace_objects.get(pk=item.pk)


def _quoted(field):
    return f"{ANNOTATION_WORDS} {field} against {RECORDING_URL} and {ORDINARY_URL}"


def _annotate(organization, workspace, queue, item):
    """A text label scored on ``item`` whose value and notes, the item's notes
    and its review notes each quote the call's recording and an ordinary URL.
    Returns the label."""
    label = _create_label(organization, workspace, name="Remark", label_type="text")
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=1)
    Score.objects.create(
        queue_item=item,
        label=label,
        value={"text": _quoted("value")},
        notes=_quoted("score notes"),
        organization=organization,
        workspace=workspace,
        source_type=QueueItemSourceType.CALL_EXECUTION.value,
        call_execution_id=item.call_execution_id,
    )
    QueueItemNote.objects.create(
        queue_item=item,
        notes=_quoted("item notes"),
        organization=organization,
        workspace=workspace,
    )
    item.review_notes = _quoted("review notes")
    item.save(update_fields=["review_notes"])
    return label


def _fail_level_lookups(monkeypatch):
    """Every lookup of a run's level fails, as it does with the database down:
    the single one and the one a page asks at once."""

    def down(*_args, **_kwargs):
        raise OperationalError("level lookup unavailable")

    monkeypatch.setattr("simulate.services.harness_evals.harness_artifact_level", down)
    monkeypatch.setattr("simulate.services.harness_evals.harness_artifact_levels", down)


def _text(value):
    return json.dumps(value, default=str)


def _unwrap(data):
    return data.get("result", data) if isinstance(data, dict) else data


def _export_row(auth_client, queue):
    response = auth_client.get(f"{QUEUE_URL}{queue.id}/export/")
    assert response.status_code == status.HTTP_200_OK, response.data
    (row,) = _unwrap(response.data)
    return row


def _annotate_detail(auth_client, queue, item):
    response = auth_client.get(
        f"{QUEUE_URL}{queue.id}/items/{item.id}/annotate-detail/"
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    return _unwrap(response.data)["item"]


def _served(surface, auth_client, queue, item):
    """What ``surface`` serves of ``item``, as text: the content read, the
    queue export's source, or annotate-detail's content with its preview."""
    if surface == "content":
        return _text(helpers.resolve_source_content(item))
    if surface == "export":
        return _text(_export_row(auth_client, queue)["source"])
    detail = _annotate_detail(auth_client, queue, item)
    return _text([detail["source_content"], detail["source_preview"]])


def _store_preview(item):
    """Store a preview with ``item`` that quotes the call's recording, so the
    list serves what its gate decides (a call's own preview holds no URL)."""
    item.source_preview = {
        "type": "call_execution",
        "status": "completed",
        "name": f"Replay at {RECORDING_URL}",
    }
    item.save(update_fields=["source_preview"])


def _listed_rows(auth_client, queue):
    response = auth_client.get(f"{QUEUE_URL}{queue.id}/items/")
    assert response.status_code == status.HTTP_200_OK, response.data
    data = _unwrap(response.data)
    return data["results"] if isinstance(data, dict) else data


def _export_fields(auth_client, queue):
    response = auth_client.get(f"{QUEUE_URL}{queue.id}/export-fields/")
    assert response.status_code == status.HTTP_200_OK, response.data
    return _unwrap(response.data)["fields"]


def _dataset_export(auth_client, queue, item, name, columns):
    """Export the completed ``item`` of ``queue`` to a new dataset with
    ``columns`` (column name to field id) and return each cell's text by its
    column name."""
    item.status = QueueItemStatus.COMPLETED.value
    item.save(update_fields=["status"])
    response = auth_client.post(
        f"{QUEUE_URL}{queue.id}/export-to-dataset/",
        {
            "dataset_name": name,
            "column_mapping": [
                {"field": field, "column": column} for column, field in columns.items()
            ],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    dataset_id = _unwrap(response.data)["dataset_id"]
    cells = Cell.objects.filter(row__dataset_id=dataset_id, deleted=False)
    texts: dict[str, str] = {}
    for cell in cells.select_related("column"):
        value = cell.value
        texts[cell.column.name] = value if isinstance(value, str) else _text(value)
    return texts


def _assert_withheld(text):
    for url in ALL_RECORDING_URLS:
        assert url not in text
    # No URL at all, the ordinary ones included.
    assert "://" not in text
    # The rest of the call is still served.
    for words in ("customer-ended-call", TRANSCRIPT_WORDS, SUMMARY_WORDS):
        assert words in text


def _assert_kept(text):
    for url in (*ALL_RECORDING_URLS, WEB_CALL_URL, ORDINARY_URL):
        assert url in text


def _assert_beside(text, words, kept):
    """``text``, served beside the item, quotes the recording as written where
    ``kept``, and holds no URL at all, its words left, otherwise."""
    assert words in text
    assert (RECORDING_URL in text) is kept
    if not kept:
        assert "://" not in text


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("surface", SURFACES)
def test_a_call_item_of_a_run_that_keeps_no_recordings_is_served_without_them(
    auth_client, organization, workspace, surface, level
):
    queue, item = _seed(auth_client, organization, workspace, level)

    _assert_withheld(_served(surface, auth_client, queue, item))


# The control, which passes before the gate too and pins that it withholds
# only where the run keeps no recordings.
@pytest.mark.parametrize("level", KEPT_LEVELS)
@pytest.mark.parametrize("surface", SURFACES)
def test_a_call_item_of_a_run_that_keeps_recordings_is_served_as_it_is(
    auth_client, organization, workspace, surface, level
):
    queue, item = _seed(auth_client, organization, workspace, level)

    _assert_kept(_served(surface, auth_client, queue, item))


def test_a_withheld_call_item_keeps_what_the_annotate_view_reads(
    auth_client, organization, workspace
):
    # The annotate view draws the call from the call detail by ``call_id``,
    # and falls back to the input and output.
    _, item = _seed(auth_client, organization, workspace, "traces")

    content = helpers.resolve_source_content(item)

    assert content["type"] == "call_execution"
    assert content["call_id"] == str(item.call_execution_id)
    assert content["metadata"]["language"] == "en"
    vapi = content["provider_call_data"]["vapi"]
    assert vapi["endedReason"] == "customer-ended-call"
    assert "recording" not in vapi
    assert TRANSCRIPT_WORDS in _text(content["output"])


@pytest.mark.parametrize(("level", "kept"), LEVEL_VERDICTS)
def test_the_item_list_serves_a_call_preview_as_the_calls_content(
    auth_client, organization, workspace, level, kept
):
    queue, item = _seed(auth_client, organization, workspace, level)
    _store_preview(item)

    (row,) = _listed_rows(auth_client, queue)

    preview = row["source_preview"]
    assert preview["status"] == "completed"
    assert (RECORDING_URL in _text(preview)) is kept
    if not kept:
        assert "://" not in _text(preview)


@pytest.mark.parametrize(("level", "kept"), LEVEL_VERDICTS)
def test_the_export_field_listing_is_built_from_the_served_call(
    auth_client, organization, workspace, level, kept
):
    queue, _ = _seed(auth_client, organization, workspace, level)

    fields = _export_fields(auth_client, queue)

    ids = {field["id"] for field in fields}
    # The rest of the call is offered either way.
    assert "attr:metadata.language" in ids
    assert "attr:provider_call_data.vapi.endedReason" in ids
    # A recording entry is offered only where the call is served with it.
    assert (PROVIDER_RECORDING_FIELD in ids) is kept
    if not kept:
        assert "://" not in _text(fields)


@pytest.mark.parametrize(("level", "kept"), LEVEL_VERDICTS)
def test_the_dataset_export_writes_a_call_item_as_it_is_served(
    auth_client, organization, workspace, level, kept
):
    queue, item = _seed(auth_client, organization, workspace, level)
    label = _annotate(organization, workspace, queue, item)

    cells = _dataset_export(
        auth_client,
        queue,
        item,
        f"Call at {level}",
        {
            "output": "output",
            "provider recording": PROVIDER_RECORDING_FIELD,
            "provider web call": "attr:provider_call_data.vapi.webCallUrl",
            "metadata recording": "attr:metadata.stereo_recording_url",
            "judge explanation": "eval:judge:explanation",
            "label notes": f"label:{label.id}:notes",
            "item notes": "item_notes",
            "review notes": "review_notes",
        },
    )

    _assert_beside(cells["output"], TRANSCRIPT_WORDS, kept)
    _assert_beside(cells["judge explanation"], EVAL_WORDS, kept)
    for column in ("label notes", "item notes", "review notes"):
        _assert_beside(cells[column], ANNOTATION_WORDS, kept)
    # The call's own entries, recordings and not, are written only where kept.
    written = {
        "provider recording": PROVIDER_RECORDING_URLS[0],
        "provider web call": WEB_CALL_URL,
        "metadata recording": METADATA_RECORDING_URLS[3],
    }
    for column, url in written.items():
        assert cells[column] == (url if kept else "")
    if not kept:
        assert "://" not in _text(cells)


@pytest.mark.parametrize(("level", "kept"), LEVEL_VERDICTS)
def test_the_export_serves_the_text_beside_a_call_item_as_its_content(
    auth_client, organization, workspace, level, kept
):
    queue, item = _seed(auth_client, organization, workspace, level)
    _annotate(organization, workspace, queue, item)

    row = _export_row(auth_client, queue)

    _assert_beside(_text(row["evals"]), EVAL_WORDS, kept)
    for served in (
        row["annotations"],
        row["annotation_metrics"],
        row["item_notes"],
        row["review"],
    ):
        _assert_beside(_text(served), ANNOTATION_WORDS, kept)


# The csv holds the annotators' text only (no source, no evals).
@pytest.mark.parametrize(("level", "kept"), LEVEL_VERDICTS)
def test_the_csv_export_writes_the_text_beside_a_call_item_as_its_content(
    auth_client, organization, workspace, level, kept
):
    queue, item = _seed(auth_client, organization, workspace, level)
    _annotate(organization, workspace, queue, item)

    response = auth_client.get(
        f"{QUEUE_URL}{queue.id}/export/", {"export_format": "csv"}
    )

    assert response.status_code == status.HTTP_200_OK
    _assert_beside(response.content.decode(), ANNOTATION_WORDS, kept)


@pytest.mark.parametrize("surface", SURFACES)
def test_a_call_item_with_no_recording_verdict_is_not_served(
    auth_client, organization, workspace, monkeypatch, surface
):
    # The run keeps its recordings, so only the missing verdict decides.
    queue, item = _seed(auth_client, organization, workspace, "full")
    _fail_level_lookups(monkeypatch)

    if surface == "content":
        with pytest.raises(SourceRecordingsUnavailable):
            helpers.resolve_source_content(item)
        return
    url = (
        f"{QUEUE_URL}{queue.id}/export/"
        if surface == "export"
        else f"{QUEUE_URL}{queue.id}/items/{item.id}/annotate-detail/"
    )
    response = auth_client.get(url)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.data["code"] == "service_unavailable"
    for recording in ALL_RECORDING_URLS:
        assert recording not in response.content.decode()


def test_a_gate_built_to_withhold_serves_a_call_item_with_no_verdict_withheld(
    auth_client, organization, workspace, monkeypatch
):
    _, item = _seed(auth_client, organization, workspace, "full")
    _fail_level_lookups(monkeypatch)

    content = helpers.resolve_source_content(
        item, recording_gate=SourceRecordingGate(unavailable="withhold")
    )

    _assert_withheld(_text(content))


def test_the_item_list_serves_a_call_preview_with_no_verdict_with_no_url(
    auth_client, organization, workspace, monkeypatch
):
    queue, item = _seed(auth_client, organization, workspace, "full")
    _store_preview(item)
    _fail_level_lookups(monkeypatch)

    (row,) = _listed_rows(auth_client, queue)

    assert row["source_preview"]["status"] == "completed"
    assert "://" not in _text(row["source_preview"])


def test_the_export_field_listing_with_no_verdict_offers_no_recording(
    auth_client, organization, workspace, monkeypatch
):
    queue, _ = _seed(auth_client, organization, workspace, "full")
    _fail_level_lookups(monkeypatch)

    fields = _export_fields(auth_client, queue)

    ids = {field["id"] for field in fields}
    assert "attr:metadata.language" in ids
    assert PROVIDER_RECORDING_FIELD not in ids
    assert "://" not in _text(fields)


def test_the_dataset_export_writes_a_call_item_with_no_verdict_withheld(
    auth_client, organization, workspace, monkeypatch
):
    # Written withheld, not stopped half way.
    queue, item = _seed(auth_client, organization, workspace, "full")
    _fail_level_lookups(monkeypatch)

    cells = _dataset_export(
        auth_client,
        queue,
        item,
        "Call with no verdict",
        {
            "output": "output",
            "provider recording": PROVIDER_RECORDING_FIELD,
            "judge explanation": "eval:judge:explanation",
        },
    )

    assert TRANSCRIPT_WORDS in cells["output"]
    assert EVAL_WORDS in cells["judge explanation"]
    assert cells["provider recording"] == ""
    assert "://" not in _text(cells)


def test_the_text_beside_an_item_whose_call_is_gone_is_served_with_no_url(
    auth_client, organization, workspace
):
    # The item names no call any more: no verdict is reached for it, so what
    # is served beside it holds no URL, though the call's run kept them.
    queue, item = _seed(auth_client, organization, workspace, "full")
    _annotate(organization, workspace, queue, item)
    QueueItem.no_workspace_objects.filter(pk=item.pk).update(call_execution=None)

    row = _export_row(auth_client, queue)

    assert row["source"] == {"type": "call_execution", "deleted": True}
    for served in (row["annotations"], row["item_notes"], row["review"]):
        text = _text(served)
        assert ANNOTATION_WORDS in text
        assert "://" not in text


def test_a_call_preview_passes_only_after_its_content_was_kept():
    # An item whose call the gate never decided never passes its preview
    # through: it is served with no URL.
    gate = SourceRecordingGate()
    item = type(
        "Item",
        (),
        {"id": uuid.uuid4(), "source_type": QueueItemSourceType.CALL_EXECUTION.value},
    )()
    preview = {"name": f"Replay at {RECORDING_URL}", "status": "completed"}

    undecided = gate.preview(item, dict(preview))

    assert "://" not in json.dumps(undecided)
    assert undecided["status"] == "completed"


def _seed_page(auth_client, organization, workspace, size, name):
    """A queue of ``size`` call items, each naming a call of a run test of its
    own that keeps no recordings."""
    queue = AnnotationQueue.objects.get(pk=_create_queue(auth_client, name=name))
    for _ in range(size):
        run_test, _, (call,) = _voice_run(organization, workspace)
        _own(run_test, "traces", organization, workspace)
        QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.CALL_EXECUTION.value,
            call_execution=call,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.PENDING.value,
        )
    return queue


@pytest.mark.parametrize("surface", ("list", "export"))
def test_a_page_of_call_items_asks_the_levels_of_its_runs_at_once(
    auth_client, organization, workspace, surface
):
    asked = {}
    for size in (2, 5):
        queue = _seed_page(
            auth_client, organization, workspace, size, f"{surface} of {size}"
        )
        path = "items" if surface == "list" else "export"

        with CaptureQueriesContext(connection) as captured:
            response = auth_client.get(f"{QUEUE_URL}{queue.id}/{path}/")

        assert response.status_code == status.HTTP_200_OK, response.data
        data = _unwrap(response.data)
        rows = data["results"] if isinstance(data, dict) else data
        assert len(rows) == size
        if surface == "export":
            for row in rows:
                assert "://" not in _text(row["source"])
        asked[size] = len(_harness_job_queries(captured))

    # The levels of the page's runs are asked once, not once per item: a
    # lookup per item fails the equality, as 5 items then cost more than 2.
    assert asked[2] == asked[5] > 0
