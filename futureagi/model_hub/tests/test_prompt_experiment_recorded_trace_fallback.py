"""PG16 regression tests for recorded_trace fallback when OTEL is disabled."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from django.test import override_settings
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.models import Organization
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import (
    DatasetVersion,
    ExperimentRun,
    ExperimentRunItem,
)
from model_hub.services.experiment_run_traces import (
    RECORDED_TRACE_METADATA_KEY,
    deterministic_recorded_trace_ids,
    list_run_traces,
    record_item_recorded_trace,
)
from tracer.models.trace import Trace
from tracer.views.trace import TraceView


@pytest.mark.django_db
@override_settings(OTEL_ENABLED=False)
def test_two_row_prompt_experiment_resolves_recorded_traces_with_otel_disabled_without_stubbing_read_traces():
    org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:8]}")
    other_org = Organization.objects.create(name=f"OtherOrg-{uuid.uuid4().hex[:8]}")
    dataset = Dataset.no_workspace_objects.create(
        name=f"PromptExp-{uuid.uuid4().hex[:8]}",
        organization=org,
    )
    dataset_version = DatasetVersion.no_workspace_objects.create(
        dataset=dataset,
    )
    run = ExperimentRun.no_workspace_objects.create(
        dataset_version=dataset_version,
        task_kind=ExperimentRun.TaskKind.PROMPT,
        status=ExperimentRun.Status.COMPLETED,
    )

    example_1 = uuid.uuid4()
    example_2 = uuid.uuid4()
    item_1 = ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=example_1,
        trial_number=1,
        status=ExperimentRunItem.Status.COMPLETED,
        input={"prompt": "row 1 question"},
        output={"response": "row 1 answer"},
        latency_ms=120.5,
        cost=0.001,
    )
    item_2 = ExperimentRunItem.no_workspace_objects.create(
        run=run,
        example_id=example_2,
        trial_number=1,
        status=ExperimentRunItem.Status.COMPLETED,
        input={"prompt": "row 2 question"},
        output={"response": "row 2 answer"},
        latency_ms=145.0,
        cost=0.002,
    )

    # With OTEL_ENABLED=False, record_item_recorded_trace populates deterministic
    # trace_id / root_span_id and metadata["recorded_trace"] for each row.
    rec_1 = record_item_recorded_trace(item_1, model="gpt-4o-mini")
    rec_2 = record_item_recorded_trace(item_2, model="gpt-4o-mini")

    item_1.refresh_from_db()
    item_2.refresh_from_db()

    expected_tid_1, expected_sid_1 = deterministic_recorded_trace_ids(
        run.id, example_1, 1
    )
    expected_tid_2, expected_sid_2 = deterministic_recorded_trace_ids(
        run.id, example_2, 1
    )
    assert item_1.trace_id == expected_tid_1
    assert item_1.root_span_id == expected_sid_1
    assert item_2.trace_id == expected_tid_2
    assert item_2.root_span_id == expected_sid_2
    assert item_1.metadata[RECORDED_TRACE_METADATA_KEY]["trace_id"] == expected_tid_1
    assert item_2.metadata[RECORDED_TRACE_METADATA_KEY]["trace_id"] == expected_tid_2
    assert rec_1["run_id"] == str(run.id)
    assert rec_2["run_id"] == str(run.id)

    # 1. list_run_traces WITHOUT stubbing read_traces resolves both rows (empty project scope)
    page_empty_scope = list_run_traces(run, project_ids=[])
    assert page_empty_scope.items_with_trace == 2
    assert page_empty_scope.not_joined == []
    assert {row["trace_id"] for row in page_empty_scope.traces} == {
        expected_tid_1,
        expected_tid_2,
    }
    assert all(row["trace_run_id"] == str(run.id) for row in page_empty_scope.traces)
    assert all(row["span_count"] == 1 for row in page_empty_scope.traces)

    # 2. list_run_traces WITHOUT stubbing read_traces resolves both rows even with a project_id
    #    when the ClickHouse span store does not hold the trace (e.g. OTEL_ENABLED=False)
    page_with_project = list_run_traces(run, project_ids=[str(uuid.uuid4())])
    assert page_with_project.items_with_trace == 2
    assert page_with_project.not_joined == []
    assert {row["trace_id"] for row in page_with_project.traces} == {
        expected_tid_1,
        expected_tid_2,
    }

    # 3. TraceView.retrieve resolves BOTH traces (dashed UUID and 32-hex) via recorded_trace fallback
    factory = APIRequestFactory()
    view = TraceView()

    def _call_retrieve(raw_tid: str, caller_org: Organization):
        raw_req = factory.get(f"/tracer/traces/{raw_tid}/")
        req: Any = Request(raw_req)
        req.organization = caller_org
        req.workspace = None
        req._user = SimpleNamespace(organization=caller_org, is_authenticated=True)
        with patch(
            "tracer.services.clickhouse.v2.query_builders.trace_detail.TraceDetailHandlerV2.fetch",
            side_effect=Trace.DoesNotExist("scope_searched"),
        ):
            return view.retrieve(req, pk=raw_tid)

    resp_1 = _call_retrieve(expected_tid_1, org)
    assert resp_1.status_code == 200
    body_1 = resp_1.data["result"]
    assert body_1["trace"]["id"] == expected_tid_1
    assert body_1["trace"]["output"] == {"response": "row 1 answer"}
    assert len(body_1["observation_spans"]) == 1
    assert body_1["observation_spans"][0]["id"] == expected_sid_1
    assert body_1["summary"]["span_count"] == 1
    assert body_1["summary"]["error_count"] == 0

    # Compact 32-hex trace_id also resolves
    resp_2 = _call_retrieve(uuid.UUID(expected_tid_2).hex, org)
    assert resp_2.status_code == 200
    body_2 = resp_2.data["result"]
    assert body_2["trace"]["id"] == expected_tid_2
    assert body_2["trace"]["output"] == {"response": "row 2 answer"}

    # Cross-organization caller MUST NOT see another org's recorded_trace
    resp_cross_org = _call_retrieve(expected_tid_1, other_org)
    assert resp_cross_org.status_code == 404
