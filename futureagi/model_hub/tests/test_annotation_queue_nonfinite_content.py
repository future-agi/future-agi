"""Span input and output in the annotation workspace and downloaded sources."""

import csv
import io
import json
from dataclasses import replace
from unittest import mock

import pytest
from rest_framework import status

from model_hub.tests.test_annotation_export_async import _make_job, _render_text
from model_hub.tests.test_annotation_queues_ch_sources import (
    CH_READER_PATH,
    QUEUE_URL,
    _make_chspan,
    _project,
    _queue,
    _ReaderCM,
    _span_item,
    _trace_item,
)

pytestmark = pytest.mark.usefixtures("trace_evidence_names_nothing")


@pytest.fixture(params=[_span_item, _trace_item], ids=["span", "trace"])
def queue_item(request, organization, workspace, user):
    project = _project(organization, workspace)
    span = replace(
        _make_chspan(project_id=project.id),
        input='{"scores": [NaN, Infinity, -Infinity, 1e400, 0.25, null], "ok": true}',
        output="1e400",
    )
    queue = _queue(organization, workspace, user, project)
    item = request.param(organization, workspace, queue, span, project)
    with mock.patch(CH_READER_PATH, return_value=_ReaderCM(span)):
        yield item


def _assert_content(source):
    assert source["input"] == {
        "scores": ["NaN", "Infinity", "-Infinity", "1e400", 0.25, None],
        "ok": True,
    }
    assert source["output"] == "1e400"
    assert source["metadata"] == {"k": "v"}


@pytest.mark.django_db
def test_annotate_detail_renders_nonfinite_content(auth_client, queue_item):
    url = f"{QUEUE_URL}{queue_item.queue_id}/items/{queue_item.pk}/annotate-detail/"
    response = auth_client.get(url)
    assert response.status_code == status.HTTP_200_OK
    body = json.loads(response.content, parse_constant=pytest.fail)
    _assert_content(body["result"]["item"]["source_content"])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("export_format", ["json", "csv"])
def test_queue_exports_render_nonfinite_content(
    auth_client, queue_item, organization, workspace, user, export_format
):
    queue = queue_item.queue
    response = auth_client.get(
        f"{QUEUE_URL}{queue.pk}/export/", {"export_format": export_format}
    )
    assert response.status_code == status.HTTP_200_OK
    job = _make_job(queue, organization, workspace, user, export_format)
    background, count, _ = _render_text(job)
    assert count == 1

    for document in (response.content.decode(), background):
        if export_format == "csv":
            row = next(csv.DictReader(io.StringIO(document)))
            source = json.loads(row["source"], parse_constant=pytest.fail)
        else:
            payload = json.loads(document, parse_constant=pytest.fail)
            rows = payload["result"] if isinstance(payload, dict) else payload
            source = rows[0]["source"]
        _assert_content(source)
