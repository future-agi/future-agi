"""What the project's Automation rules window asks of the project rule routes."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AutomationRule,
    QueueItem,
)
from model_hub.models.choices import AnnotatorRole, DataTypeChoices
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    create_workspace_viewer,
)
from model_hub.tests.test_annotation_automation_and_pairwise_queues import (
    _api_call,
    _setup_tenant,
)
from model_hub.utils.annotation_queue_helpers import (
    AUTOMATION_RULE_DISABLED_ERROR,
    _add_source_ids_to_queue,
    evaluate_rule,
)
from tracer.models.trace import Trace

pytestmark = pytest.mark.django_db


def _queue(org, ws, user):
    queue = AnnotationQueue.no_workspace_objects.create(
        name=f"Queue-{uuid.uuid4().hex[:8]}",
        status="active",
        organization=org,
        workspace=ws,
        created_by=user,
    )
    AnnotationQueueAnnotator.no_workspace_objects.update_or_create(
        queue=queue,
        user=user,
        defaults={
            "role": AnnotatorRole.MANAGER.value,
            "roles": [AnnotatorRole.MANAGER.value],
        },
    )
    return queue


@pytest.fixture
def window():
    org, ws, user, project = _setup_tenant()

    def call(method, path="", *, as_user=user, data=None):
        return _api_call(
            method,
            f"/model-hub/projects/{project.pk}/automation-rules/{path}",
            user=as_user,
            org=org,
            ws=ws,
            data=data,
        )

    return SimpleNamespace(
        org=org,
        ws=ws,
        user=user,
        project=project,
        queue=_queue(org, ws, user),
        call=call,
    )


def _payload(window, **changes):
    """What RuleEditor (project-automation-rules.jsx) sends."""
    return {
        "name": "Route failures",
        "destination": "queue",
        "sampling_rate": 100,
        "queue": str(window.queue.pk),
        "source_type": "trace",
        "trigger_frequency": "hourly",
        "conditions": {
            "operator": "and",
            "filter": [],
            "scope": {
                "project_id": str(window.project.pk),
                "is_voice_call": False,
                "remove_simulation_calls": False,
            },
        },
        **changes,
    }


def _create(window, **changes):
    response = window.call("post", data=_payload(window, **changes))
    assert response.status_code == 201, response.data
    return response.data


def test_a_saved_rule_is_listed_edited_and_deleted(window):
    created = _create(window)
    listed = window.call("get").data
    assert listed["count"] == 1
    assert listed["next"] is None
    row = listed["results"][0]
    # The fields the window's table and form read.
    assert {
        key: row[key]
        for key in (
            "name",
            "queue",
            "destination",
            "trigger_frequency",
            "enabled",
            "sampling_rate",
            "routed_count",
            "last_triggered_at",
            "source_type",
            "dataset",
            "column_span_mapping",
            "webhook_url",
            "has_webhook_secret",
            "action_config",
        )
    } == {
        "name": "Route failures",
        "queue": window.queue.pk,
        "destination": "queue",
        "trigger_frequency": "hourly",
        "enabled": True,
        "sampling_rate": 100,
        "routed_count": 0,
        "last_triggered_at": None,
        "source_type": "trace",
        "dataset": None,
        "column_span_mapping": [],
        "webhook_url": "",
        "has_webhook_secret": False,
        "action_config": {},
    }
    edited = window.call(
        "patch",
        f"{created['id']}/",
        data=_payload(window, name="Daily", trigger_frequency="daily"),
    )
    assert edited.status_code == 200, edited.data
    assert edited.data["trigger_frequency"] == "daily"
    assert window.call("delete", f"{created['id']}/").status_code == 204
    assert window.call("get").data["count"] == 0


def test_a_queue_rule_without_a_queue_is_refused(window):
    """It used to end in a database error (500)."""
    response = window.call("post", data=_payload(window, queue=None))
    assert response.status_code == 400
    assert "Choose an annotation queue." in str(response.data)
    assert not AutomationRule.no_workspace_objects.filter(
        project=window.project
    ).exists()


def test_run_now_of_a_switched_off_rule_adds_nothing(window):
    """A switched-off queue rule used to fill its queue all the same."""
    rule = _create(window, enabled=False)
    with patch(
        "model_hub.views.project_automation.evaluate_rule",
        side_effect=AssertionError("a switched-off rule ran"),
    ):
        response = window.call("post", f"{rule['id']}/evaluate/", data={})
    assert response.status_code == 400
    assert response.data == {
        "matched": 0,
        "added": 0,
        "duplicates": 0,
        "error": AUTOMATION_RULE_DISABLED_ERROR,
    }


def test_a_rule_whose_dataset_is_gone_can_still_be_switched_off(window):
    dataset = Dataset.no_workspace_objects.create(
        name=f"DS-{uuid.uuid4().hex[:8]}",
        organization=window.org,
        workspace=window.ws,
        model_type="GenerativeLLM",
    )
    column = Column.no_workspace_objects.create(
        dataset=dataset,
        name="input",
        data_type=DataTypeChoices.TEXT.value,
        source="OTHERS",
    )
    rule = _create(
        window,
        destination="dataset",
        queue=None,
        dataset=str(dataset.pk),
        column_span_mapping=[{"column_id": str(column.pk), "span_field": "input"}],
    )
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(deleted=True)
    off = window.call("patch", f"{rule['id']}/", data={"enabled": False})
    assert off.status_code == 200, off.data
    assert off.data["enabled"] is False
    on = window.call("patch", f"{rule['id']}/", data={"enabled": True})
    assert on.status_code == 400


def test_a_queue_page_rule_whose_dataset_is_gone_can_still_be_switched_off(window):
    """The queue's own page saves the same rule without a project of its own."""
    dataset = Dataset.no_workspace_objects.create(
        name=f"DS-{uuid.uuid4().hex[:8]}",
        organization=window.org,
        workspace=window.ws,
        model_type="GenerativeLLM",
        deleted=True,
    )
    rule = AutomationRule.no_workspace_objects.create(
        name="To a deleted dataset",
        queue=window.queue,
        organization=window.org,
        created_by=window.user,
        source_type="trace",
        destination="dataset",
        dataset=dataset,
        column_span_mapping=[
            {"column_id": str(uuid.uuid4()), "span_field": "input"},
        ],
        conditions={"scope": {"project_id": str(window.project.pk)}},
    )

    def patch_rule(data):
        return _api_call(
            "patch",
            f"/model-hub/annotation-queues/{window.queue.pk}"
            f"/automation-rules/{rule.pk}/",
            user=window.user,
            org=window.org,
            ws=window.ws,
            data=data,
        )

    off = patch_rule({"enabled": False})
    assert off.status_code == 200, off.data
    rule.refresh_from_db()
    assert rule.enabled is False
    for change in ({"enabled": True}, {"enabled": False, "name": "Other"}):
        assert patch_rule(change).status_code == 400


def test_a_manager_can_retire_the_rules_of_an_archived_queue(window):
    """Archived queues refused every change, and their rules kept counting."""
    manager, member = (
        create_workspace_member(window.org, window.ws, email_prefix=prefix)
        for prefix in ("rules-manager", "rules-member")
    )
    AnnotationQueueAnnotator.no_workspace_objects.create(
        queue=window.queue,
        user=manager,
        role=AnnotatorRole.MANAGER.value,
        roles=[AnnotatorRole.MANAGER.value],
    )
    AnnotationQueueAnnotator.no_workspace_objects.create(
        queue=window.queue,
        user=member,
        role=AnnotatorRole.ANNOTATOR.value,
        roles=[AnnotatorRole.ANNOTATOR.value],
    )
    path = f"{_create(window)['id']}/"
    second = f"{_create(window)['id']}/"
    off = {"enabled": False}
    # The role still decides while the queue is live.
    assert window.call("patch", path, as_user=member, data=off).status_code == 403
    assert window.call("delete", path, as_user=member).status_code == 403

    AnnotationQueue.no_workspace_objects.filter(pk=window.queue.pk).update(deleted=True)

    assert window.call("patch", path, as_user=member, data=off).status_code == 403
    assert window.call("delete", path, as_user=member).status_code == 403
    for change in ({"enabled": True}, {"name": "Other"}, {**off, "name": "Other"}):
        refused = window.call("patch", path, as_user=manager, data=change)
        assert refused.status_code == 403, refused.data
    run = window.call("post", f"{path}evaluate/", as_user=manager, data={})
    assert run.status_code == 403

    switched = window.call("patch", path, as_user=manager, data=off)
    assert switched.status_code == 200, switched.data
    assert switched.data["enabled"] is False
    assert window.call("delete", path, as_user=manager).status_code == 204
    # An administrator manages every queue without a seat in it.
    assert window.call("delete", second).status_code == 204
    assert window.call("get").data["count"] == 0


def test_a_viewer_is_refused_and_the_plan_limit_says_its_reason(window):
    viewer = create_workspace_viewer(window.org, window.ws, email_prefix="rules-viewer")
    assert window.call("get", as_user=viewer).status_code == 403
    assert window.call("post", as_user=viewer, data=_payload(window)).status_code == 403
    reason = "You've reached the 1 automation rules limit"
    service = SimpleNamespace(
        can_create=lambda *_: SimpleNamespace(allowed=False, reason=reason)
    )
    with patch(
        "tfc.ee_gates.get_entitlement_service", return_value=service, create=True
    ):
        limited = window.call("post", data=_payload(window))
    assert limited.status_code == 403
    assert reason in str(limited.data)
    assert not AutomationRule.no_workspace_objects.filter(
        project=window.project
    ).exists()


def _queued_traces(window):
    return {
        str(value)
        for value in QueueItem.objects.filter(
            queue=window.queue, deleted=False
        ).values_list("trace_id", flat=True)
    }


@pytest.mark.parametrize(
    ("rate", "sampled", "expected"),
    [(100, None, [0, 1, 2]), (0, None, []), (50, [1], [1])],
)
def test_a_queue_rule_keeps_to_its_sampling_rate(window, rate, sampled, expected):
    """The window offers a rate for every destination; queues took everything."""
    traces = [
        Trace.objects.create(name=f"trace-{n}", project=window.project, input={})
        for n in range(3)
    ]
    ids = [str(trace.pk) for trace in traces]
    rule = AutomationRule.no_workspace_objects.get(
        pk=_create(window, sampling_rate=rate)["id"]
    )
    with patch(
        "tracer.selectors.eval_tasks.continuous_candidates.sample_public_ids",
        return_value=tuple(ids[n] for n in sampled or []),
    ) as sample:
        result = _add_source_ids_to_queue(
            rule, ids, len(ids), project_id=window.project.pk
        )
    # Nothing was cut off: what sampling leaves out is not "truncated".
    assert result == {"matched": 3, "added": len(expected), "duplicates": 0}
    assert _queued_traces(window) == {ids[n] for n in expected}
    # Only a rate between the two ends asks ClickHouse.
    assert sample.called is (sampled is not None)

    # The same rule without a filter or a scope, which only the API can save.
    QueueItem.objects.filter(queue=window.queue).delete()
    rule.conditions = {}
    with patch(
        "tracer.selectors.eval_tasks.continuous_candidates.sample_public_ids",
        return_value=tuple(ids[n] for n in sampled or []),
    ):
        result = evaluate_rule(rule, user=window.user)
    assert result == {"matched": 3, "added": len(expected), "duplicates": 0}
    assert _queued_traces(window) == {ids[n] for n in expected}


def test_a_rule_whose_sample_cannot_be_read_adds_nothing(window):
    trace = Trace.objects.create(name="trace", project=window.project, input={})
    rule = AutomationRule.no_workspace_objects.get(
        pk=_create(window, sampling_rate=50)["id"]
    )
    with patch(
        "tracer.selectors.eval_tasks.continuous_candidates.sample_public_ids",
        side_effect=TimeoutError("too slow"),
    ):
        result = _add_source_ids_to_queue(rule, [str(trace.pk)], 1)
        rule.conditions = {}
        unfiltered = evaluate_rule(rule, user=window.user)
    assert result["added"] == 0
    assert result["error"]
    assert unfiltered == result
    assert _queued_traces(window) == set()
