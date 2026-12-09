"""A capped failures-only sessions preview lists every root trace of a failing session.

Read against the test ClickHouse. Past the 200-span cap the preview reads the
window's failing ids first, then lists and counts only the rows that carry one.
A session that holds a failing trace is a failing session, so all of its root
traces are listed, as the uncapped per-row filter lists them, not only the
failing trace's own root.
"""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from model_hub.models.choices import ModelTypes
from tracer.models.project import Project
from tracer.services.dataset_sources import MAX_SOURCES, preview_sources

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

# The dict shape tracer.tests._ch_seed.seed_ch_spans adapts, as the PG -> CH
# backfill reads it.
_SPAN_KEYS = (
    "id",
    "trace_id",
    "project_id",
    "project_version_id",
    "org_id",
    "parent_span_id",
    "name",
    "observation_type",
    "operation_name",
    "status",
    "status_message",
    "start_time",
    "end_time",
    "latency_ms",
    "model",
    "provider",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost",
    "input",
    "output",
    "span_attributes",
    "resource_attributes",
    "metadata",
    "tags",
    "span_events",
    "end_user_id",
    "trace_session_id",
    "prompt_version_id",
    "prompt_label_id",
    "custom_eval_config_id",
    "semconv_source",
    "model_parameters",
    "input_images",
    "eval_input",
    "eval_attributes",
    "eval_status",
    "service_name",
    "gen_ai_system",
    "gen_ai_operation",
    "input_gcs_url",
    "output_gcs_url",
    "created_at",
    "updated_at",
    "deleted",
)


def _root(project, trace_id, session_id, start):
    row = dict.fromkeys(_SPAN_KEYS)
    row.update(
        id=f"root-{trace_id}",
        trace_id=trace_id,
        project_id=str(project.id),
        org_id=str(project.organization_id),
        name="root",
        observation_type="chain",
        start_time=start,
        end_time=start,
        trace_session_id=session_id,
        span_attributes={},
        resource_attributes={},
        metadata={},
        tags=[],
        span_events=[],
        model_parameters={},
        input_images=[],
        eval_input={},
        eval_attributes={},
        service_name="",
        created_at=start,
        updated_at=start,
        deleted=False,
    )
    return row


def test_capped_failures_sessions_preview_lists_every_root_trace_of_a_failing_session(
    clean_ch, organization, workspace
):
    from tracer.models.observation_span import EvalLogger
    from tracer.models.trace import Trace
    from tracer.tests._ch_seed import seed_ch_spans

    project = Project.no_workspace_objects.create(
        name="capped sessions",
        trace_type="observe",
        organization=organization,
        workspace=workspace,
        model_type=ModelTypes.GENERATIVE_LLM.value,
    )
    now = timezone.now()
    failing_session = str(uuid4())
    siblings = [str(uuid4()) for _ in range(3)]
    # Every span starts at least a minute back: the window's upper bound is bound
    # to the second, so a span stamped this very second could fall past it.
    rows = [
        _root(project, trace_id, failing_session, now - timedelta(minutes=index + 1))
        for index, trace_id in enumerate(siblings)
    ]
    # Past the cap: more root spans in the window than the preview lists.
    rows += [
        _root(project, str(uuid4()), str(uuid4()), now - timedelta(minutes=10 + i))
        for i in range(MAX_SOURCES)
    ]
    seed_ch_spans(rows)
    failing = siblings[-1]
    Trace.no_workspace_objects.create(id=failing, project=project, name="failing")
    EvalLogger.no_workspace_objects.create(
        trace_id=failing,
        observation_span_id=f"root-{failing}",
        status="completed",
        output_bool=False,
    )

    result = preview_sources(
        project, {"source_kind": "sessions", "failures_only": True}
    )

    assert sorted(item["trace_id"] for item in result["items"]) == sorted(siblings)
    assert {item["session_id"] for item in result["items"]} == {failing_session}
    assert result["limited"] is False
    assert result["matching"] == 1
