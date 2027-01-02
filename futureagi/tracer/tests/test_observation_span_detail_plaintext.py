"""Regression tests for span input/output on trace and span detail APIs."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from rest_framework import status

from model_hub.models.ai_model import AIModel
from tracer.models.project import Project

STARTED = datetime(2026, 9, 22, 16, 27, 36, 543000, tzinfo=UTC)


def _span_row(project_id, trace_id, span_id, **overrides):
    row = {
        "project_id": str(project_id),
        "id": span_id,
        "trace_id": trace_id,
        "parent_span_id": "",
        "name": span_id,
        "observation_type": "llm",
        "start_hour": STARTED.replace(minute=0, second=0, microsecond=0),
        "start_time": STARTED,
        "end_time": STARTED + timedelta(seconds=1),
        "service_name": "test-service",
        "input": "",
        "output": "",
        "model": "gpt-4o-mini",
        "model_parameters": "{}",
        "latency_ms": 1000,
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cost": 0.0,
        "status": "OK",
        "status_message": "",
        "tags": "[]",
        "span_events": "[]",
        "provider": "openai",
        "span_attributes": "{}",
        "project_version_id": None,
        "custom_eval_config_id": None,
        "trace_session_id": None,
        "metadata_json": "{}",
        "resource_attrs": "{}",
        "attrs_string": {},
        "attrs_number": {},
        "attrs_bool": {},
        "_version": 1,
    }
    row.update(overrides)
    return row


class _FakeSpanAnalytics:
    """Minimal ClickHouse analytics double for observation-span detail reads."""

    def __init__(self, rows):
        self.rows = rows

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        scoped = [
            row
            for row in self.rows
            if row["project_id"] in params.get("detail_project_ids", ())
        ]
        if "latest_physical_spans" in query:
            wanted = {
                (project_id, trace_id, span_id)
                for project_id, trace_id, span_id, _start_us in params[
                    "detail_span_identities"
                ]
            }
            return SimpleNamespace(
                data=[
                    row
                    for row in scoped
                    if (row["project_id"], row["trace_id"], row["id"]) in wanted
                ]
            )
        if "%(detail_span_id)s" in query:
            candidates = [
                row for row in scoped if row["id"] == params["detail_span_id"]
            ]
        elif "%(detail_trace_id)s" in query:
            candidates = [
                row for row in scoped if row["trace_id"] == params["detail_trace_id"]
            ]
        else:
            return SimpleNamespace(data=[])
        return SimpleNamespace(
            data=[
                {
                    "project_id": row["project_id"],
                    "trace_id": row["trace_id"],
                    "span_id": row["id"],
                    "start_time": row["start_time"],
                    "latest_is_deleted": 0,
                    "latest_version": row["_version"],
                }
                for row in candidates
            ]
        )


def _fetch_span_detail(auth_client, user, workspace, monkeypatch, *, query=None, **row):
    project = Project.objects.create(
        name=f"Span Detail {uuid.uuid4().hex[:8]}",
        organization=user.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
        config=[],
    )
    trace_id = str(uuid.uuid4())
    span_id = f"span-{uuid.uuid4().hex[:12]}"
    analytics = _FakeSpanAnalytics([_span_row(project.id, trace_id, span_id, **row)])
    monkeypatch.setattr(
        "tracer.views.observation_span.V2AnalyticsQueryService", lambda: analytics
    )
    params = dict(query or {})
    if params.get("project_id") == "__PROJECT__":
        params["project_id"] = str(project.id)
    response = auth_client.get(f"/tracer/observation-span/{span_id}/", params)
    assert response.status_code == status.HTTP_200_OK, response.data
    return response.data["result"]["observation_span"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("raw_input", "raw_output", "expected_input", "expected_output"),
    [
        (
            "What is on my calendar this afternoon?",
            "You have a 3pm meeting.",
            "What is on my calendar this afternoon?",
            "You have a 3pm meeting.",
        ),
        (
            "{not valid json",
            "[unclosed list",
            "{not valid json",
            "[unclosed list",
        ),
        (
            json.dumps({"messages": [{"role": "user", "content": "hi"}]}),
            json.dumps([{"role": "assistant", "content": "hello"}]),
            {"messages": [{"role": "user", "content": "hi"}]},
            [{"role": "assistant", "content": "hello"}],
        ),
        (
            json.dumps("quoted json string"),
            "42",
            "quoted json string",
            42,
        ),
        (
            "",
            "",
            "",
            "",
        ),
        (
            None,
            None,
            {},
            {},
        ),
    ],
)
def test_span_detail_preserves_plaintext_and_parses_json_io(
    auth_client,
    user,
    workspace,
    monkeypatch,
    raw_input,
    raw_output,
    expected_input,
    expected_output,
):
    span = _fetch_span_detail(
        auth_client,
        user,
        workspace,
        monkeypatch,
        input=raw_input,
        output=raw_output,
    )

    assert span["input"] == expected_input
    assert span["output"] == expected_output


@pytest.mark.django_db
def test_span_detail_pinned_project_preserves_plaintext_io(
    auth_client, user, workspace, monkeypatch
):
    span = _fetch_span_detail(
        auth_client,
        user,
        workspace,
        monkeypatch,
        query={"project_id": "__PROJECT__"},
        input="Plain user prompt",
        output="Plain assistant reply",
    )

    assert span["input"] == "Plain user prompt"
    assert span["output"] == "Plain assistant reply"


@pytest.mark.django_db
def test_span_detail_keeps_structured_defaults_for_non_json_model_params_and_tags(
    auth_client, user, workspace, monkeypatch
):
    span = _fetch_span_detail(
        auth_client,
        user,
        workspace,
        monkeypatch,
        input="Plain prompt",
        output="Plain reply",
        model_parameters="not-json",
        tags="not-a-json-list",
    )

    assert span["input"] == "Plain prompt"
    assert span["output"] == "Plain reply"
    assert span["model_parameters"] == {}
    assert span["tags"] == []


def _reject_constant(token):
    pytest.fail(f"Invalid JSON number in rendered response: {token}")


@pytest.mark.django_db
@pytest.mark.parametrize("endpoint", ["trace", "observation-span"])
@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("NaN", "NaN"),
        ("Infinity", "Infinity"),
        ("-Infinity", "-Infinity"),
        ('"NaN"', "NaN"),
        ('"Infinity"', "Infinity"),
        ('"-Infinity"', "-Infinity"),
        ('{"score": NaN}', {"score": "NaN"}),
        ('{"score": Infinity}', {"score": "Infinity"}),
        ('{"score": -Infinity}', {"score": "-Infinity"}),
        (
            '{"steps": [{"scores": [NaN, Infinity, -Infinity, 0.25, null]}]}',
            {"steps": [{"scores": ["NaN", "Infinity", "-Infinity", 0.25, None]}]},
        ),
        (
            {"items": [float("nan"), float("inf"), float("-inf"), -0.5, "42"]},
            {"items": ["NaN", "Infinity", "-Infinity", -0.5, "42"]},
        ),
        ("1e400", "1e400"),
        ("-12.75", -12.75),
        (
            '{"score": 1.25, "text": "NaN in text"}',
            {"score": 1.25, "text": "NaN in text"},
        ),
    ],
)
def test_detail_renders_readable_numbers(
    auth_client, observe_project, monkeypatch, endpoint, stored, expected
):
    trace_id = str(uuid.uuid4())
    span_id = f"span-{uuid.uuid4().hex[:12]}"
    row = _span_row(observe_project.id, trace_id, span_id, input=stored, output=stored)
    analytics = _FakeSpanAnalytics([row])
    module = "trace" if endpoint == "trace" else "observation_span"
    monkeypatch.setattr(
        f"tracer.views.{module}.V2AnalyticsQueryService", lambda: analytics
    )
    detail_id = trace_id if endpoint == "trace" else span_id
    response = auth_client.get(
        f"/tracer/{endpoint}/{detail_id}/", {"project_id": str(observe_project.id)}
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    result = json.loads(response.content, parse_constant=_reject_constant)["result"]
    if endpoint == "trace":
        assert result["trace"]["output"] == expected
        span = result["observation_spans"][0]["observation_span"]
    else:
        span = result["observation_span"]
    assert span["output"] == expected
    assert span["input"] == expected
