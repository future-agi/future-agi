"""Skill trace capture on a deduplicated (items_v1) span.

The collector stores a short preview in ``spans.input`` and the real content
in ``trajectory_items``. A capture must extract segments from the full,
rebuilt content, or refuse with a 503 when a side cannot be rebuilt. It must
never turn the preview into a skill test case. Inline rows read exactly as
before. Only the ClickHouse transport is faked; authorization, hydration,
extraction and the capture transaction are real.
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from django.utils import timezone

from model_hub.models.skills_hub_v12 import HubSkillContextCapture
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v12.capture import preview_trace_capture
from model_hub.services.skills_hub.v12.trace_source import read_trace_source
from tracer.models.project import Project
from tracer.services.clickhouse.v2 import trajectory_hydration
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    payload_checksum,
    pinned_read_state,
)
from tracer.tests.trajectory_read_state_support import install_default_schema_probe

pytestmark = pytest.mark.django_db

READY = TrajectoryReadState.READY
KILLED = TrajectoryReadState.KILLED
NOT_READY = TrajectoryReadState.NOT_READY

PREVIEW = "[preview]"
USER_TEXT = "Full user question that only the trajectory store holds."
TOOL_TEXT = "Full tool result that only the trajectory store holds."
SCOPE = "synthetic-session"
OLD = datetime(2026, 1, 1, tzinfo=UTC)


def _conversation():
    messages = [
        {"role": "system", "content": "Private system instructions"},
        {"role": "user", "content": USER_TEXT},
        {"role": "assistant", "content": "Failed answer"},
        {"role": "tool", "content": [{"type": "text", "text": TOOL_TEXT}]},
    ]
    text, cuts = '{"messages":[', []
    for index, message in enumerate(messages):
        if index:
            text += ","
        start = len(text)
        text += json.dumps(message, separators=(",", ":"))
        cuts.append((start, len(text)))
    return text + "]}", cuts


FULL_INPUT, _CUTS = _conversation()


def _compacted(full_text, cuts):
    """(envelope side, hashes, items) exactly as the collector writes them."""
    gaps, hashes, items, pos = [], [], [], 0
    for start, end in cuts:
        gaps.append(full_text[pos:start])
        content = full_text[start:end]
        digest = payload_checksum(content)
        hashes.append(digest)
        items.append({"scope_id": SCOPE, "item_hash": digest, "content": content})
        pos = end
    gaps.append(full_text[pos:])
    side = {
        "g": gaps,
        "r": "m" * len(cuts),
        "il": len(full_text),
        "x": payload_checksum(full_text),
    }
    return side, hashes, items


@pytest.fixture
def source(principal, monkeypatch):
    """One span row (inline by default), its stored items, and the calls."""
    project = Project.no_workspace_objects.create(
        organization_id=principal.scope.organization_id,
        workspace_id=principal.scope.workspace_id,
        name="Synthetic compacted source",
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    now = timezone.now()
    row = {
        "project_id": str(project.pk),
        "trace_id": "synthetic-trace",
        "id": "synthetic-span",
        "start_time": now,
        "observation_type": "generation",
        "service_name": "synthetic-app",
        "_version": "1",
        "is_deleted": 0,
        "input": FULL_INPUT,
        "output": "Wrong answer",
        "span_attributes": "{}",
        "metadata_json": "{}",
    }
    state = SimpleNamespace(row=row, items=[], span_sql=[], items_sql=[])

    def execute(self, sql, params, **kwargs):
        if "FROM trajectory_items" in sql:
            state.items_sql.append((sql, params))
            wanted = set(params["traj_pairs"])
            return SimpleNamespace(
                data=[
                    dict(item)
                    for item in state.items
                    if (item["scope_id"], item["item_hash"]) in wanted
                ],
                complete=True,
            )
        assert "FROM spans FINAL" in sql
        assert params["project_id"] == str(project.pk)
        state.span_sql.append(sql)
        return SimpleNamespace(data=[dict(state.row)], complete=True)

    monkeypatch.setattr(V2AnalyticsQueryService, "execute_ch_query", execute)
    state.ref = {
        "project_id": project.pk,
        "trace_id": row["trace_id"],
        "span_id": row["id"],
        "start_time": now,
    }
    return state


def _compact(source, *, created_at=OLD, drop_item=None, promoted=False):
    side, hashes, items = _compacted(FULL_INPUT, _CUTS)
    source.row.update(
        input=PREVIEW,
        payload_encoding="items_v1",
        payload_envelope=json.dumps({"v": 2, "in": side}),
        input_item_hashes=hashes,
        output_item_hashes=[],
        tool_def_hashes=[],
        item_scope_id=SCOPE,
        created_at=created_at,
    )
    if promoted:
        source.row["span_attributes"] = json.dumps(
            {"__fi_promoted_input_key": "input.value"}
        )
    source.items = [item for index, item in enumerate(items) if index != drop_item]


def _texts(result):
    return [(segment["kind"], segment["text"]) for segment in result["segments"]]


def test_items_v1_source_segments_are_the_full_rebuilt_content(principal, source):
    _compact(source, promoted=True)
    with pinned_read_state(READY):
        result = read_trace_source(principal=principal, trace_ref=source.ref)
    assert _texts(result) == [("request", USER_TEXT), ("tool_result", TOOL_TEXT)]
    assert PREVIEW not in json.dumps(result, default=str)
    (span_sql,) = source.span_sql
    assert "payload_envelope" in span_sql and "input_item_hashes" in span_sql
    assert len(source.items_sql) == 1


def test_items_v1_capture_preview_uses_full_content(principal, context, source):
    _compact(source)
    with pinned_read_state(READY):
        segments = read_trace_source(principal=principal, trace_ref=source.ref)[
            "segments"
        ]
        result = preview_trace_capture(
            principal=principal,
            context_id=context.pk,
            trace_ref=source.ref,
            selected_segment_ids=[segments[0]["id"]],
        )
    assert [segment["text"] for segment in result["segments"]] == [USER_TEXT]
    assert PREVIEW not in json.dumps(result, default=str)


def test_items_v1_missing_item_refuses_capture(principal, context, source):
    _compact(source, drop_item=1)
    with pinned_read_state(READY), pytest.raises(SkillsHubError) as exc:
        read_trace_source(principal=principal, trace_ref=source.ref)
    assert (exc.value.code, exc.value.status) == ("capture_unavailable", 503)
    assert exc.value.detail["content_unavailable"] == ["input"]

    before = HubSkillContextCapture.objects.count()
    with pinned_read_state(READY), pytest.raises(SkillsHubError) as exc:
        preview_trace_capture(
            principal=principal,
            context_id=context.pk,
            trace_ref=source.ref,
            selected_segment_ids=["any"],
        )
    assert exc.value.status == 503
    assert HubSkillContextCapture.objects.count() == before


def test_items_v1_under_the_kill_switch_refuses_capture(principal, source):
    _compact(source)
    with pinned_read_state(KILLED), pytest.raises(SkillsHubError) as exc:
        read_trace_source(principal=principal, trace_ref=source.ref)
    assert (exc.value.code, exc.value.status) == ("capture_unavailable", 503)
    assert exc.value.detail["content_unavailable"] == ["input"]
    assert not source.items_sql


def test_items_v1_items_not_yet_visible_is_a_retryable_refusal(principal, source):
    _compact(source, created_at=timezone.now(), drop_item=1)
    with pinned_read_state(READY), pytest.raises(SkillsHubError) as exc:
        read_trace_source(principal=principal, trace_ref=source.ref)
    assert exc.value.status == 503
    assert exc.value.detail["reason"] == "items_not_yet_visible"
    assert exc.value.detail["retry_after_s"] == 5


def test_inline_row_reads_the_same_in_every_read_state(principal, source):
    results = {}
    for state in (NOT_READY, READY, KILLED):
        with pinned_read_state(state):
            results[state] = read_trace_source(
                principal=principal, trace_ref=source.ref
            )
    assert results[READY] == results[NOT_READY] == results[KILLED]
    assert _texts(results[NOT_READY]) == [
        ("request", USER_TEXT),
        ("tool_result", TOOL_TEXT),
    ]
    not_ready_sql, ready_sql, _killed_sql = source.span_sql
    assert "payload_encoding" not in not_ready_sql
    assert "payload_encoding" in ready_sql
    assert not source.items_sql


def test_read_state_probe_failure_refuses_capture(
    principal, source, monkeypatch, settings
):
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = None
    install_default_schema_probe(monkeypatch, error=RuntimeError("probe down"))
    try:
        _compact(source)
        with pytest.raises(SkillsHubError) as exc:
            read_trace_source(principal=principal, trace_ref=source.ref)
    finally:
        trajectory_hydration.reset_read_state_cache()
    assert (exc.value.code, exc.value.status) == ("capture_unavailable", 503)
    assert exc.value.detail["reason"] == "read_state_probe_failed"
    assert not source.span_sql
