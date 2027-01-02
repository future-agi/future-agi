"""Strict JSON rendering for public Observe trace and run reads."""

import json
from typing import Any

import pytest
from rest_framework import status

from tracer.services.public_query import service
from tracer.tests.test_observe_api_gaps import (
    _api_key_client,
    _make_tenant,
    _mint_api_key,
)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("resource", "suffix"),
    [
        ("traces", ""),
        ("traces", "trace-a/"),
        ("traces", "trace-a"),
        ("runs", ""),
        ("runs", "run-a/"),
    ],
)
def test_public_reads_render_nonfinite_content(
    monkeypatch: pytest.MonkeyPatch, resource: str, suffix: str
) -> None:
    org, workspace, user, project = _make_tenant("public-json")
    client = _api_key_client(
        *_mint_api_key(org, user, scope="observe:read", workspace=workspace)
    )
    first = {"id": "run-a", "trace_id": "trace-a", "public_start_us": 2}
    other = {"id": "run-b", "trace_id": "trace-b", "public_start_us": 1}
    rows: list[dict[str, Any]] = [{**first, "tags": '["run", NaN]'}]
    contents: list[dict[str, Any]] = [
        {
            **first,
            "input": '{"scores": [NaN, Infinity, -Infinity, 1e400, -1e400, 0.25]}',
            "output": "-Infinity",
            "attrs_number": {
                "low": float("-inf"),
                "high": float("inf"),
                "missing": float("nan"),
                "score": 0.5,
            },
            "attrs_string": {"label": "123"},
            "attrs_bool": {"active": 1},
        }
    ]
    if not suffix:
        rows.append({**other, "cost": 0.125})
        contents.append({**other, "input": '[42, "NaN", true, null]', "output": "3.5"})

    # Only the first time slice contains rows.
    pages = iter([rows])

    def execute(
        _query: str, params: dict[str, Any], _deadline: object
    ) -> list[dict[str, Any]]:
        if "public_content_pairs" in params:
            return contents
        if "public_tag_trace_ids" in params:
            return [{"trace_id": "trace-a", "tags": '["trace", 1e400]'}]
        return next(pages, [])

    monkeypatch.setattr(service, "_execute", execute)
    monkeypatch.setattr(service, "saved_tags_enabled", lambda: False)
    url = f"/tracer/public/v1/projects/{project.id}/{resource}/{suffix}"
    response = client.get(url)

    assert response.status_code == status.HTTP_200_OK, response.content
    body = json.loads(response.content, parse_constant=pytest.fail)
    json.dumps(body, allow_nan=False)  # Also reject exponents that overflow a float.
    if suffix:
        record = body["data"]
    else:
        record, normal = body["data"]
        assert normal["id"] == ("trace-b" if resource == "traces" else "run-b")
        assert normal["inputs"] == [42, "NaN", True, None]
        assert normal["outputs"] == 3.5
        assert normal["cost"] == 0.125

    assert record["inputs"] == {
        "scores": ["NaN", "Infinity", "-Infinity", "1e400", "-1e400", 0.25]
    }
    assert record["outputs"] == "-Infinity"
    if resource == "traces":
        assert record["id"] == "trace-a"
        assert record["tags"] == ["trace", "1e400"]
        assert "attributes" not in record
    else:
        assert record["id"] == "run-a"
        assert record["tags"] == ["run", "NaN"]
        assert record["attributes"] == {
            "low": "-Infinity",
            "high": "Infinity",
            "missing": "NaN",
            "score": 0.5,
            "label": "123",
            "active": True,
        }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ('""', ""),
        ('"123"', "123"),
        ("plain text", "plain text"),
        ("-1e400", "-1e400"),
        ({"values": [float("nan"), 0]}, {"values": ["NaN", 0]}),
    ],
)
def test_json_or_text_preserves_public_values(value: object, expected: object) -> None:
    assert service._json_or_text(value) == expected


def test_nonfinite_span_metrics_are_null() -> None:
    row = {"cost": float("nan"), "latency_ms": float("inf")}
    payload = service._span_payload(row)
    assert payload["cost"] is None
    assert payload["latency_ms"] is None
