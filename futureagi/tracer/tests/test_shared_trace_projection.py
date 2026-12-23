"""Unit tests for shared trace and error-feed payload projection."""

from __future__ import annotations

import json
import uuid
from contextlib import nullcontext
from types import SimpleNamespace

from tracer.utils import shared_trace_projection
from tracer.views import shared_link

_SAMPLE_TOKEN = "sk-proj-" + ("A" * 44)
_SAMPLE_BEARER = "Bearer " + ("b" * 36)


def _sample_detail() -> dict:
    return {
        "trace": {
            "id": "trace-1",
            "name": "root-trace",
            "input": f"call with {_SAMPLE_TOKEN}",
            "output": "response text",
            "metadata": {
                "api_key": _SAMPLE_TOKEN,
                "authorization": _SAMPLE_BEARER,
                "note": "plain note",
            },
        },
        "observation_spans": [
            {
                "observation_span": {
                    "id": "span-1",
                    "name": "llm-call",
                    "observation_type": "llm",
                    "start_time": "2026-12-23T00:00:00Z",
                    "input": f"prompt {_SAMPLE_TOKEN}",
                    "output": "@@@fi-media:abc123:audio/wav:1024@@@",
                    "metadata": {"api_key": _SAMPLE_TOKEN},
                    "span_attributes": {"custom": "value"},
                    "span_events": [{"name": "evt"}],
                },
                "children": [],
            }
        ],
        "issues": [
            {
                "cluster_id": "cluster-1",
                "origin_span_id": "span-1",
                "symptom_span_id": "span-1",
                "severity": "high",
                "status": "open",
                "title": f"Error with {_SAMPLE_TOKEN}",
            }
        ],
        "active_cluster_id": "cluster-1",
        "summary": {"total_spans": 1},
    }


def test_projected_hide_io_preserves_structure_and_hides_content() -> None:
    detail = _sample_detail()
    result = shared_trace_projection._projected(
        detail, "hide_io", shared_trace_projection._project
    )

    assert result["trace"]["id"] == "trace-1"
    assert result["trace"]["name"] == "root-trace"
    assert result["trace"]["input"] == "[hidden: io]"
    assert result["trace"]["output"] == "[hidden: io]"
    assert result["trace"]["metadata"] == {}

    span = result["observation_spans"][0]["observation_span"]
    assert span["id"] == "span-1"
    assert span["name"] == "llm-call"
    assert span["input"] == "[hidden: io]"
    assert span["output"] == "[hidden: io]"
    assert span["metadata"] == {}
    assert span["span_attributes"] == {}
    assert span["span_events"] == []

    assert result["active_cluster_id"] == "cluster-1"
    assert result["issues"] == [
        {
            "cluster_id": "cluster-1",
            "origin_span_id": "span-1",
            "symptom_span_id": "span-1",
            "severity": "high",
            "status": "open",
            "title": "[hidden: io]",
        }
    ]


def test_default_mode_scrubs_credentials_and_keeps_media_tokens(monkeypatch) -> None:
    monkeypatch.setattr(shared_trace_projection, "_policy_mode", lambda _pid: None)
    detail = _sample_detail()
    result = shared_trace_projection.project_shared_trace_detail(detail, "proj-1")

    serialized = json.dumps(result)
    assert _SAMPLE_TOKEN not in serialized
    assert _SAMPLE_BEARER not in serialized
    assert result["trace"]["metadata"]["api_key"] == "[hidden: credential-field]"
    assert result["trace"]["metadata"]["note"] == "plain note"
    assert (
        result["observation_spans"][0]["observation_span"]["output"]
        == "@@@fi-media:abc123:audio/wav:1024@@@"
    )


def test_masker_keeps_media_data_uri_and_masks_text(monkeypatch) -> None:
    calls: list[str] = []

    def fake_scrub(text: str, *, strict: bool = False) -> str:
        calls.append(text)
        return text.replace("alice@example.com", "<EMAIL_ADDRESS>")

    monkeypatch.setattr(
        shared_trace_projection.pii_scrubber, "scrub_pii_in_string", fake_scrub
    )
    masker = shared_trace_projection._Masker()
    data_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAUA"
    assert masker._text(data_uri) == data_uri
    assert calls == []

    assert masker._text("contact alice@example.com") == "contact <EMAIL_ADDRESS>"
    assert calls == ["contact alice@example.com"]


def test_issues_keep_structural_keys_under_rewriting_masker() -> None:
    detail = _sample_detail()
    result = shared_trace_projection._project(detail, lambda _v: "MASKED")
    issue = result["issues"][0]
    assert issue["cluster_id"] == "cluster-1"
    assert issue["origin_span_id"] == "span-1"
    assert issue["symptom_span_id"] == "span-1"
    assert issue["severity"] == "high"
    assert issue["status"] == "open"
    assert issue["title"] == "MASKED"


def test_scrub_budget_exceeded_falls_back_to_hide_io(monkeypatch) -> None:
    monkeypatch.setattr(shared_trace_projection, "SHARED_SCRUB_MAX_CHARS", 20)
    detail = _sample_detail()
    result = shared_trace_projection._projected(
        detail, None, shared_trace_projection._project
    )
    assert result["trace"]["input"] == "[hidden: io]"
    assert result["observation_spans"][0]["observation_span"]["input"] == "[hidden: io]"
    assert result["trace"]["id"] == "trace-1"


def test_signed_url_query_params_vs_s3_presigned(monkeypatch) -> None:
    monkeypatch.setattr(shared_trace_projection, "_policy_mode", lambda _pid: None)
    azure_sas = "https://acct.blob.core.windows.net/c/f?sv=2023-01-01&sig=secret123"
    s3_url = (
        "https://bucket.s3.amazonaws.com/k?"
        "X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=deadbeef"
    )
    detail = {
        "trace": {"id": "t-url", "input": azure_sas, "output": s3_url},
        "observation_spans": [],
        "summary": {"total_spans": 0},
    }
    result = shared_trace_projection.project_shared_trace_detail(detail, "proj-1")
    assert "secret123" not in result["trace"]["input"]
    assert "X-Amz-Signature=deadbeef" in result["trace"]["output"]


def test_resolve_resource_trace_applies_projection_and_policy_failure_hides(
    monkeypatch,
) -> None:
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    project_id = str(uuid.uuid4())
    trace_id = str(uuid.uuid4())
    raw_span = {
        "id": "span-1",
        "trace_id": trace_id,
        "parent_id": None,
        "name": "root",
        "input": f"hello {_SAMPLE_TOKEN}",
        "output": "world",
        "metadata": {"api_key": _SAMPLE_TOKEN},
    }
    reader = SimpleNamespace(list_by_trace=lambda trace_id, project_id=None: [raw_span])
    monkeypatch.setattr(
        shared_link, "_get_shared_trace_project_id", lambda *_: project_id
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", lambda: nullcontext(reader)
    )
    monkeypatch.setattr(CHSpanReader, "to_django_dict", staticmethod(lambda s: dict(s)))
    monkeypatch.setattr(
        "tracer.models.trace.Trace.no_workspace_objects",
        SimpleNamespace(
            filter=lambda **_kw: SimpleNamespace(first=lambda: None),
        ),
    )

    link = SimpleNamespace(
        id=uuid.uuid4(),
        resource_type="trace",
        resource_id=trace_id,
        organization=None,
        workspace=None,
    )

    # Privacy off: credentials scrubbed, structure intact.
    orig_policy_mode = shared_trace_projection._policy_mode
    monkeypatch.setattr(shared_trace_projection, "_policy_mode", lambda _pid: None)
    resolved = shared_link._resolve_resource(link)
    assert resolved is not None
    dumped = json.dumps(resolved)
    assert _SAMPLE_TOKEN not in dumped
    assert "[hidden: credential-field]" in dumped
    assert resolved["summary"]["total_spans"] == 1

    # Policy lookup failure: fails closed to hide_io.
    def _boom(_pid):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(shared_trace_projection, "_redaction_mode", _boom)
    monkeypatch.setattr(shared_trace_projection, "_policy_mode", orig_policy_mode)
    hidden = shared_link._resolve_resource(link)
    assert hidden is not None
    assert hidden["trace"]["input"] == "[hidden: io]"
    assert hidden["observation_spans"][0]["observation_span"]["input"] == "[hidden: io]"


def test_project_shared_trace_detail_handles_deep_span_chain(monkeypatch) -> None:
    monkeypatch.setattr(shared_trace_projection, "_policy_mode", lambda _pid: None)
    node: dict = {"observation_span": {"id": "leaf", "input": "ok"}, "children": []}
    for i in range(1200):
        node = {
            "observation_span": {"id": f"s-{i}", "input": "ok"},
            "children": [node],
        }
    detail = {
        "trace": {"id": str(uuid.uuid4())},
        "observation_spans": [node],
        "summary": {"total_spans": 1201},
    }
    projected = shared_trace_projection.project_shared_trace_detail(detail, "proj-1")
    cur = projected["observation_spans"][0]
    depth = 0
    while cur["children"]:
        cur = cur["children"][0]
        depth += 1
    assert depth == 1200
    assert cur["observation_span"]["id"] == "leaf"
