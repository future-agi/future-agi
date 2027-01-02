"""The span reader and public trace links keep unusual numbers readable."""

import json
import uuid

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.services.clickhouse.v2.span_reader import _maybe_json
from tracer.tests._ch_seed import _get_ch_client, delete_ch_spans
from tracer.tests.test_shared_link_resolve import _share_trace


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("NaN", "NaN"),
        ("Infinity", "Infinity"),
        ("-Infinity", "-Infinity"),
        ("1e400", "1e400"),
        ("-1.2E+400", "-1.2E+400"),
        ('"1e400"', "1e400"),
        ('{"n": NaN, "label": "valid"}', {"n": "NaN", "label": "valid"}),
        ({"scores": [float("inf"), 0.5]}, {"scores": ["Infinity", 0.5]}),
        ("plain text", "plain text"),
        ("{incomplete", "{incomplete"),
        ("0", 0),
        ("false", False),
        ("null", None),
        ("", None),
        (None, None),
    ],
)
def test_maybe_json_preserves_readable_span_content(stored, expected):
    assert _maybe_json(stored) == expected


@pytest.mark.django_db
def test_public_trace_matches_detail_for_nonfinite_content(
    api_client, auth_client, project, request
):
    # Insert the stored strings directly so the write adapter cannot normalize them.
    trace_id = str(uuid.uuid4())
    row = {
        "project_id": str(project.id),
        "trace_id": trace_id,
        "id": f"span_{uuid.uuid4().hex[:16]}",
        "observation_type": "agent",
        "name": "root",
        "start_time": timezone.now(),
        "input": "NaN",
        "output": '{"scores": [NaN, Infinity, -Infinity, 1e400, 0.25], "text": "ok"}',
    }
    client = _get_ch_client()
    try:
        client.insert("spans", [list(row.values())], column_names=list(row))
    finally:
        client.close()

    request.addfinalizer(lambda: delete_ch_spans([row["id"]]))
    detail = auth_client.get(f"/tracer/trace/{trace_id}/")
    assert detail.status_code == status.HTTP_200_OK
    link = _share_trace(auth_client, trace_id)
    assert link.status_code == status.HTTP_201_CREATED
    shared = api_client.get(f"/tracer/shared/{link.json()['result']['token']}/")
    assert shared.status_code == status.HTTP_200_OK

    for response, key in ((detail, "result"), (shared, "data")):
        data = json.loads(response.content, parse_constant=pytest.fail)[key]
        root = data["observation_spans"][0]["observation_span"]
        assert root["id"] == row["id"]
        for record in (data["trace"], root):
            assert record["input"] == "NaN"
            assert record["output"] == {
                "scores": ["NaN", "Infinity", "-Infinity", "1e400", 0.25],
                "text": "ok",
            }
