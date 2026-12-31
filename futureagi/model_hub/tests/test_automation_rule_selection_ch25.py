"""Automation rules on spans stored in a real ClickHouse.

A rule of the form carries no time range, so its run selects from the whole
history of the project. Only the hour and the attributes of the spans are made
up here; the statements, the readers and the writes are the real ones.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from clickhouse_driver.errors import ServerException

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AutomationRule,
    AutomationRuleReceipt,
    QueueItem,
)
from model_hub.models.choices import AnnotatorRole, DataTypeChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services import (
    automation_actions,
    automation_destinations,
    bulk_selection,
)
from model_hub.tasks.annotation_automation import run_due_automation_rules
from model_hub.tests.test_annotation_automation_and_pairwise_queues import (
    _api_call,
    _setup_tenant,
)
from model_hub.utils.annotation_queue_helpers import (
    AUTOMATION_RULE_CONTINUES_ERROR,
    AUTOMATION_RULE_TIME_LIMIT_ERROR,
    evaluate_rule,
)
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.tests._ch_seed import _get_ch_client, seed_ch_spans

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

# The spans of the large project, over ninety days.
LARGE = 300_000
SPAN, TRACE = "observation_span", "trace"
ERRORED = {
    "column_id": "status",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "ERROR",
    },
}


def _attribute(name, kind, value):
    return {
        "column_id": name,
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": kind,
            "filter_op": "equals",
            "filter_value": value,
        },
    }


def _trace(project, index, started, **shape):
    """A trace of a root and two children, as the collector stores them."""
    trace_id = str(uuid.uuid4())
    root_id = uuid.uuid4().hex[:16]
    return [
        SimpleNamespace(
            id=root_id if child == 0 else uuid.uuid4().hex[:16],
            trace_id=trace_id,
            project_id=project.id,
            project=project,
            parent_span_id=None if child == 0 else root_id,
            name="chat" if child == 0 else "llm",
            observation_type="agent" if child == 0 else "llm",
            start_time=started + timedelta(milliseconds=child),
            end_time=started + timedelta(seconds=1),
            created_at=started,
            updated_at=started,
            latency_ms=1000,
            input=f"question {index}-{child}",
            output=f"answer {index}-{child}",
            status=shape.get("status", "OK"),
            span_attributes=shape.get("attributes", {}),
        )
        for child in range(3)
    ]


@pytest.fixture
def tenant():
    """A project with one trace a minute in the last hour, and one trace from
    forty days ago, before the thirty days a list shows without a time range."""
    org, ws, user, project = _setup_tenant()
    now = datetime.now(UTC).replace(tzinfo=None)
    spans = _trace(project, 0, now - timedelta(days=40), status="ERROR")
    for index in range(1, 60):
        gold = index % 10 == 0
        spans += _trace(
            project,
            index,
            now - timedelta(minutes=index),
            status="ERROR" if gold else "OK",
            attributes={"tier": "gold", "score": 7.0} if gold else {"tier": "free"},
        )
    seed_ch_spans(spans)
    dataset = Dataset.no_workspace_objects.create(
        name=f"DS-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=ws,
        model_type="GenerativeLLM",
    )
    column = Column.no_workspace_objects.create(
        dataset=dataset,
        name="question",
        data_type=DataTypeChoices.TEXT.value,
        source="OTHERS",
    )
    yield SimpleNamespace(
        org=org,
        ws=ws,
        user=user,
        project=project,
        dataset=dataset,
        column=column,
        spans=spans,
    )
    client = _get_ch_client()
    try:
        client.command(
            f"ALTER TABLE spans DELETE WHERE project_id = '{project.id}'"  # noqa: S608
        )
    finally:
        client.close()


def _rule(tenant, source_type, filters=(), **fields):
    fields = {
        "destination": "dataset",
        "dataset": tenant.dataset,
        "column_span_mapping": [
            {"column_id": str(tenant.column.pk), "span_field": "input"}
        ],
        **fields,
    }
    return AutomationRule.no_workspace_objects.create(
        name="Copy to a dataset",
        organization=tenant.org,
        project=tenant.project,
        source_type=source_type,
        conditions={
            "filter": list(filters),
            "scope": {"project_id": str(tenant.project.pk)},
        },
        trigger_frequency="hourly",
        created_by=tenant.user,
        **fields,
    )


def _queue(tenant):
    queue = AnnotationQueue.no_workspace_objects.create(
        name=f"Q-{uuid.uuid4().hex[:8]}",
        status="active",
        organization=tenant.org,
        workspace=tenant.ws,
        project=tenant.project,
        created_by=tenant.user,
    )
    AnnotationQueueAnnotator.no_workspace_objects.update_or_create(
        queue=queue,
        user=tenant.user,
        defaults={
            "role": AnnotatorRole.MANAGER.value,
            "roles": [AnnotatorRole.MANAGER.value],
        },
    )
    return queue


CONDITIONS = {
    "no condition": ([], 60),
    "status": ([ERRORED], 6),
    "text attribute": ([_attribute("tier", "text", "gold")], 5),
    "number attribute": ([_attribute("score", "number", 7)], 5),
}


@pytest.fixture
def statements(monkeypatch):
    """The statements a run sends to ClickHouse through the list readers."""
    sent = []
    execute = V2AnalyticsQueryService.execute_ch_query

    def counted(self, query, *args, **kwargs):
        sent.append(query)
        return execute(self, query, *args, **kwargs)

    monkeypatch.setattr(V2AnalyticsQueryService, "execute_ch_query", counted)
    return sent


@pytest.mark.parametrize("condition", CONDITIONS)
@pytest.mark.parametrize("source_type", [SPAN, TRACE])
def test_a_rule_copies_the_whole_history_of_a_small_project(
    tenant, statements, source_type, condition
):
    filters, traces = CONDITIONS[condition]
    expected = traces * (3 if source_type == SPAN else 1)
    rule = _rule(tenant, source_type, filters)

    started = time.monotonic()
    result = evaluate_rule(rule, user=tenant.user)
    took = time.monotonic() - started

    assert not result.get("error"), (result, took)
    assert result["added"] == expected, (result, took)
    assert Row.no_workspace_objects.filter(dataset=tenant.dataset).count() == expected
    # The empty years before the first span are crossed in widening steps.
    assert len(statements) <= 60, (len(statements), took)


def test_a_webhook_rule_sends_the_spans_of_a_small_project(tenant, monkeypatch):
    sent = []
    monkeypatch.setattr(
        automation_actions,
        "deliver",
        lambda _rule, payload, _secret, **_: sent.append(payload) or True,
    )
    rule = _rule(
        tenant,
        SPAN,
        [_attribute("tier", "text", "gold")],
        destination="webhook",
        dataset=None,
        column_span_mapping=[],
        webhook_url="https://hooks.example.com/events",
        webhook_secret=automation_actions.encrypt_secret("a-strong-signing-secret"),
    )

    result = evaluate_rule(rule, user=tenant.user)

    assert not result.get("error"), result
    assert result["added"] == len(sent) == 15


def _stopping_after(monkeypatch, pages):
    """The real span selection, out of time after ``pages`` pages; its cursors."""
    cursors = []
    read = bulk_selection.resolve_filtered_span_ids

    def resolver(**kwargs):
        if len(cursors) >= pages:
            raise ReadDeadlineExceeded("read deadline exceeded")
        cursors.append(kwargs["cursor"])
        return read(**kwargs)

    monkeypatch.setattr(bulk_selection, "resolve_filtered_span_ids", resolver)
    return cursors


def test_the_hourly_run_goes_on_where_a_run_reached_its_time_limit(tenant, monkeypatch):
    monkeypatch.setattr(automation_destinations, "SCAN_PAGE_SIZE", 50)
    rule = _rule(tenant, SPAN)
    who = {"user": tenant.user, "org": tenant.org, "ws": tenant.ws}
    rows = Row.no_workspace_objects.filter(dataset=tenant.dataset)

    with monkeypatch.context() as limited:
        _stopping_after(limited, pages=2)
        stopped = _api_call(
            "post",
            f"/model-hub/projects/{tenant.project.pk}/automation-rules/"
            f"{rule.pk}/evaluate/",
            **who,
        )
    assert stopped.status_code == 400
    assert stopped.data["error"] == AUTOMATION_RULE_CONTINUES_ERROR
    assert not rows.exists()

    cursors = _stopping_after(monkeypatch, pages=100)
    summary = run_due_automation_rules()

    assert summary["errors"] == 0, summary
    assert summary["added"] == rows.count() == len(tenant.spans)
    assert cursors[0].seen_rows == 100
    # Nothing is left over for the run after it.
    assert evaluate_rule(rule, user=tenant.user)["added"] == 0


def test_a_run_without_a_step_forward_starts_again(tenant, monkeypatch):
    rule = _rule(tenant, SPAN)
    with monkeypatch.context() as limited:
        _stopping_after(limited, pages=0)
        result = evaluate_rule(rule, user=tenant.user)
    assert result["error"] == AUTOMATION_RULE_TIME_LIMIT_ERROR

    assert evaluate_rule(rule, user=tenant.user)["added"] == len(tenant.spans)


def test_an_edited_filter_is_read_from_the_top(tenant, monkeypatch):
    monkeypatch.setattr(automation_destinations, "SCAN_PAGE_SIZE", 50)
    rule = _rule(tenant, SPAN)
    with monkeypatch.context() as limited:
        _stopping_after(limited, pages=2)
        assert evaluate_rule(rule, user=tenant.user)["error"]

    rule.conditions = {**rule.conditions, "filter": [ERRORED]}
    rule.save(update_fields=["conditions"])

    assert evaluate_rule(rule, user=tenant.user)["added"] == 18


def test_a_kept_item_added_under_another_filter_is_not_added_again(tenant, monkeypatch):
    monkeypatch.setattr(automation_destinations, "SCAN_PAGE_SIZE", 50)
    rule = _rule(tenant, SPAN)
    everything = rule.conditions
    with monkeypatch.context() as limited:
        _stopping_after(limited, pages=2)
        assert evaluate_rule(rule, user=tenant.user)["error"]

    rule.conditions = {**everything, "filter": [ERRORED]}
    rule.save(update_fields=["conditions"])
    assert evaluate_rule(rule, user=tenant.user)["added"] == 18

    rule.conditions = everything
    rule.save(update_fields=["conditions"])
    cursors = _stopping_after(monkeypatch, pages=100)
    assert evaluate_rule(rule, user=tenant.user)["added"] == len(tenant.spans) - 18
    assert cursors[0].seen_rows == 100
    rows = Row.no_workspace_objects.filter(dataset=tenant.dataset)
    assert rows.count() == len(tenant.spans)


def test_a_read_refused_for_the_load_keeps_the_place_of_the_run(tenant, monkeypatch):
    monkeypatch.setattr(automation_destinations, "SCAN_PAGE_SIZE", 50)
    rule = _rule(tenant, SPAN)
    execute = V2AnalyticsQueryService.execute_ch_query
    with monkeypatch.context() as loaded:
        pages = _stopping_after(loaded, pages=100)

        def refuse_the_third_page(self, *args, **kwargs):
            if len(pages) == 3:
                raise ServerException("memory limit", code=241)
            return execute(self, *args, **kwargs)

        loaded.setattr(
            V2AnalyticsQueryService, "execute_ch_query", refuse_the_third_page
        )
        result = evaluate_rule(rule, user=tenant.user)
    assert result["error"] == AUTOMATION_RULE_CONTINUES_ERROR

    cursors = _stopping_after(monkeypatch, pages=100)
    assert evaluate_rule(rule, user=tenant.user)["added"] == len(tenant.spans)
    assert cursors[0].seen_rows == 100


@pytest.mark.parametrize(
    ("filters", "matching"), [([], None), ([_attribute("tier", "text", "rare")], 40)]
)
def test_a_rule_on_a_large_project_reads_a_small_part_of_it(
    tenant, statements, settings, filters, matching
):
    """More items than one run may add are told from the newest of them, and a
    rare value is found by steps over days, not over the rows between."""
    # This is about the statements, whose number does not depend on the machine.
    settings.BULK_SELECTION_DEADLINE_MS = 60_000
    client = _get_ch_client()
    try:
        client.command(
            "INSERT INTO spans (project_id, org_id, observation_type, start_time, "
            "end_time, trace_id, id, name, input, status, attrs_string) SELECT "
            f"'{tenant.project.id}', '{tenant.org.id}', 'llm', "
            f"now64(6) - toIntervalSecond(number * {90 * 86400 / LARGE:.6f}) AS t, t, "
            "toString(generateUUIDv4(number)), lower(hex(sipHash64(number, 1))), "
            "'llm', 'question', 'OK', "
            f"map('tier', if(number % {LARGE // 40} = 0, 'rare', 'free')) "
            f"FROM numbers({LARGE})"
        )
    finally:
        client.close()
    rule = _rule(tenant, SPAN, filters)

    started = time.monotonic()
    result = evaluate_rule(rule, user=tenant.user)
    took = time.monotonic() - started

    if matching:
        assert result.get("added") == matching, (result, len(statements), took)
    else:
        assert result.get("added") == 10_000, (result, took)
        assert result.get("truncated") is True, (result, took)
    assert len(statements) <= (1000 if matching else 200), (len(statements), took)


def test_a_voice_rule_copies_the_calls_of_a_small_project(tenant):
    call = _trace(tenant.project, 200, datetime.now(UTC) - timedelta(minutes=5))
    call[0].observation_type = "conversation"
    seed_ch_spans(call)
    rule = _rule(tenant, TRACE)
    rule.conditions["scope"]["is_voice_call"] = True
    rule.save(update_fields=["conditions"])

    result = evaluate_rule(rule, user=tenant.user)

    assert not result.get("error"), result
    assert result["added"] == 1


@pytest.mark.parametrize("condition", CONDITIONS)
@pytest.mark.parametrize("source_type", [SPAN, TRACE])
def test_a_rule_fills_a_queue_from_a_small_project(tenant, source_type, condition):
    filters, traces = CONDITIONS[condition]
    expected = traces * (3 if source_type == SPAN else 1)
    queue = _queue(tenant)
    rule = _rule(
        tenant,
        source_type,
        filters,
        destination="queue",
        queue=queue,
        dataset=None,
        column_span_mapping=[],
    )

    started = time.monotonic()
    result = evaluate_rule(rule, user=tenant.user)
    took = time.monotonic() - started

    assert not result.get("error"), (result, took)
    assert result["added"] == expected, (result, took)
    assert QueueItem.objects.filter(queue=queue).count() == expected


def test_the_rule_of_the_form_runs_and_a_second_run_adds_only_what_is_new(tenant):
    """What the form sends with nothing changed but the name and the column."""
    rules = f"/model-hub/projects/{tenant.project.pk}/automation-rules/"
    who = {"user": tenant.user, "org": tenant.org, "ws": tenant.ws}
    made = _api_call(
        "post",
        rules,
        **who,
        data={
            "name": "Copy to a dataset",
            "source_type": SPAN,
            "destination": "dataset",
            "dataset": str(tenant.dataset.pk),
            "column_span_mapping": [
                {"column_id": str(tenant.column.pk), "span_field": "input"}
            ],
            "sampling_rate": 100,
            "trigger_frequency": "hourly",
            "conditions": {"filter": []},
        },
    )
    assert made.status_code == 201, made.data

    first = _api_call("post", f"{rules}{made.data['id']}/evaluate/", **who)
    assert first.status_code == 200, first.data
    assert first.data["added"] == len(tenant.spans)
    written = Cell.no_workspace_objects.filter(dataset=tenant.dataset)
    assert set(written.values_list("value", flat=True)) == {
        span.input for span in tenant.spans
    }

    late = _trace(tenant.project, 99, datetime.now(UTC).replace(tzinfo=None))
    seed_ch_spans(late)
    second = _api_call("post", f"{rules}{made.data['id']}/evaluate/", **who)
    assert second.status_code == 200, second.data
    assert second.data["added"] == len(late)
    settled = AutomationRuleReceipt.objects.filter(rule_id=made.data["id"])
    assert settled.count() == len(tenant.spans) + len(late)
