"""Regression tests for OME-1541: SDK ``tag.tags`` propagation and Observe Tag filter.

Verifies that:
1. SDK ``tag.tags`` collected on spans propagate onto Trace.tags during Django
   ingestion, without clobbering existing trace tags.
2. The Tag filter of the Observe trace list returns the traces tagged so.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services import instant_eval_rows as rows_service
from tracer.services.topics.scope import _window_item
from tracer.tests._tdb_seed import seed_spans, seed_traces
from tracer.utils.trace_ingestion import (
    _bulk_update_traces,
    _merge_trace_tags,
    _normalize_trace_tags,
    _prepare_trace_update_data,
)


def test_normalize_and_merge_sdk_tags():
    assert _normalize_trace_tags('["prod", "canary", "prod", ""]') == ["prod", "canary"]
    assert _normalize_trace_tags(["alpha", "beta", "alpha"]) == ["alpha", "beta"]
    assert _normalize_trace_tags("smoke-tag") == ["smoke-tag"]
    assert _normalize_trace_tags('{"not": "list"}') == []
    assert _normalize_trace_tags(None) == []
    assert _merge_trace_tags(["manual-tag"], ["prod", "manual-tag", "canary"]) == [
        "manual-tag",
        "prod",
        "canary",
    ]
    # A tag saved from the UI keeps its shape and counts as its name.
    saved = {"name": "vip", "color": "#7857FC"}
    assert _merge_trace_tags([saved, "beta"], ["vip", "prod"]) == [
        saved,
        "beta",
        "prod",
    ]


def test_prepare_trace_update_data_propagates_sdk_tags_from_root_and_child_spans():
    trace_id = str(uuid.uuid4())
    project = SimpleNamespace(id=uuid.uuid4())
    traces_to_update: dict[str, dict] = defaultdict(dict)

    _prepare_trace_update_data(
        traces_to_update,
        {"trace": trace_id, "project": project},
        {"parent_span_id": None, "input": "hi", "tags": ["prod", "canary"]},
        {},
    )
    _prepare_trace_update_data(
        traces_to_update,
        {"trace": trace_id, "project": project},
        {"parent_span_id": "root-span", "tags": ["canary", "team:core"]},
        {},
    )

    assert traces_to_update[trace_id]["tags"] == ["prod", "canary", "team:core"]


@pytest.mark.integration
@pytest.mark.django_db
def test_bulk_update_traces_merges_sdk_tags_only_into_live_batch_project_traces(
    observe_project,
):
    """SDK tags merge into the stored tags of the batch project's live trace;
    a trace of another project and a soft-deleted trace keep their tags."""
    other_project = Project.objects.create(
        name="SDK Tags Other Project",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    live_trace = Trace.objects.create(project=observe_project, tags=["manual-tag"])
    foreign_trace = Trace.objects.create(project=other_project, tags=["foreign-tag"])
    deleted_trace = Trace.objects.create(project=observe_project, tags=["old-tag"])
    deleted_trace.delete()
    deleted_row = Trace.all_objects.using("default").get(id=deleted_trace.id)

    incoming = ["prod", "manual-tag", "canary"]
    traces_to_update = {
        str(trace.id): {"tags": list(incoming)}
        for trace in (live_trace, foreign_trace, deleted_row)
    }
    all_traces = {trace.id: trace for trace in (live_trace, foreign_trace, deleted_row)}

    _bulk_update_traces(traces_to_update, all_traces, observe_project.id)

    stored = Trace.all_objects.using("default")
    assert stored.get(id=live_trace.id).tags == ["manual-tag", "prod", "canary"]
    assert stored.get(id=foreign_trace.id).tags == ["foreign-tag"]
    assert stored.get(id=deleted_row.id).tags == ["old-tag"]


@pytest.mark.django_db
def test_the_tag_filter_of_the_trace_list_finds_sdk_tagged_traces(observe_project):
    pid = str(observe_project.id)
    start = datetime(2026, 12, 1, 9, tzinfo=UTC)
    tags = {"tagged": ["prod", "canary"], "untagged": [], "other": ["staging"]}
    traces = {
        name: Trace.objects.create(project=observe_project, name=name, tags=values)
        for name, values in tags.items()
    }
    seed_traces(traces.values())
    names = {str(trace.id): name for name, trace in traces.items()}
    seed_spans(
        {
            "project_id": pid,
            "trace_id": str(traces[name].id),
            "id": f"{pid}-{name}",
            "observation_type": "llm",
            "name": "call",
            "status": "OK",
            "tags": values,
            "start_time": start,
            "end_time": start + timedelta(seconds=1),
        }
        for name, values in tags.items()
    )

    def found(op, value):
        item = {
            "column_id": "tags",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "array",
                "filter_op": op,
                "filter_value": value,
            },
        }
        window = _window_item(start - timedelta(hours=1), start + timedelta(hours=1))
        view = rows_service.view_rows(pid, "traces", [item, window])
        batches = view.id_batches(deadline=rows_service.view_deadline())
        return {names[one] for ids in batches for one in ids}

    assert found("contains", ["prod"]) == {"tagged"}
    assert found("contains", ["staging", "canary"]) == {"tagged", "other"}
    # A part of a tag's name is another tag.
    assert found("contains", ["pro"]) == set()
