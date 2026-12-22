"""What stands out reads what Topics knows of a run's rows: each row's topic in
the "want" lens (a merged topic as the one it went into, a hidden one as
Other) and the attributes its reading kept (channel, plan…). The summary
counts them once the run has settled, where Topics is live, and the rows
endpoint filters by them as it does by any other group."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from tracer.models.topics import TopicConfig, TopicConfigStatus, TopicStatus
from tracer.services import instant_eval_summary as summary_service
from tracer.services.topics import store
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.tests.test_instant_eval_scale import ROWS, _summary
from tracer.tests.test_instant_eval_scale import answered_run as answered_run
from tracer.tests.test_instant_eval_scale import billed as billed
from tracer.tests.test_instant_eval_scale import category as category
from tracer.tests.test_instant_eval_scale import fake_view as fake_view
from tracer.tests.test_instant_eval_scale import (
    instant_eval_enabled as instant_eval_enabled,
)
from tracer.tests.test_instant_eval_scale import started as started
from tracer.tests.test_instant_eval_scale import yes_no as yes_no

pytestmark = pytest.mark.django_db

READ_AT = datetime(2026, 10, 13, tzinfo=UTC)


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    """Topics and Instant eval licensed, and Topics switched on."""
    switch_on(settings, monkeypatch, "instant_eval")
    return settings


@pytest.fixture
def sorted_run(observe_project, answered_run):
    """The answered run's 12 sessions in Topics: 5 in Refund status and 2 in
    a topic merged into it, 3 in Billing, one in a hidden topic and one in
    Other. Half came by chat, half by email; all are on the pro plan, and
    each keeps its own session id."""
    task, ids = answered_run
    live(observe_project, unit="sessions")
    refund = topic(observe_project, "Refund status")
    old = topic(
        observe_project,
        "Refund delays",
        status=TopicStatus.MERGED,
        merged_into=refund,
    )
    billing = topic(observe_project, "Billing")
    noise = topic(observe_project, "Noise", status=TopicStatus.HIDDEN)
    places = [refund] * 5 + [old] * 2 + [billing] * 3 + [noise, None]
    for i, (unit_id, into) in enumerate(zip(ids, places, strict=True)):
        fact = store.upsert_fact(
            observe_project,
            "sessions",
            unit_id,
            started_at=READ_AT,
            last_seen_at=READ_AT,
            read_at=READ_AT,
            summary="Asked about a refund.",
            attrs={
                "channel": "chat" if i % 2 else "email",
                "plan_tier": "pro",
                "session.id": unit_id,
                "model": "gpt-4.1",
            },
        )
        store.assign(
            observe_project,
            "want",
            fact,
            str(into.id) if into is not None else None,
            assigned_by="centroid",
            taxonomy_version=1,
        )
    return task, ids, refund, billing


def _rows(auth_client, project, task, group) -> list[str]:
    response = auth_client.get(
        ROWS,
        {
            "project_id": str(project.id),
            "eval_task_id": str(task.id),
            "tz": "UTC",
            "group": group,
        },
    )
    assert response.status_code == 200, response.content
    return sorted(row["id"] for row in response.json()["result"]["rows"])


def _view(project, task, questions, unit="sessions", **fields):
    return summary_service.RunView(
        task_id=str(task.id),
        row_type="sessions",
        unit=unit,
        config_ids=[str(q.id) for q in questions],
        tz=ZoneInfo("UTC"),
        project_id=str(project.id),
        **fields,
    )


def test_the_summary_groups_a_settled_run_by_topic_and_attribute(
    auth_client, observe_project, yes_no, category, sorted_run
):
    task, ids, refund, billing = sorted_run
    s = _summary(auth_client, observe_project, task)
    topics = {g["key"]: g for g in s["groups"]["topic"]}
    # A merged topic counts as the one it went into; hidden is Other.
    assert {key: (g["label"], g["n"]) for key, g in topics.items()} == {
        str(refund.id): ("Refund status", 7),
        str(billing.id): ("Billing", 3),
        "__other__": ("Other", 2),
    }
    for group in topics.values():
        # Every row is counted under one answer to each question.
        assert sum(group["counts"][str(category.id)].values()) == group["n"]
        assert sum(group["counts"][str(yes_no.id)].values()) == group["n"]
    # The first row's answer failed: it counts as failed, not answered.
    assert topics[str(refund.id)]["failed"] == 1

    attrs = {g["key"]: g for g in s["groups"]["attr"]}
    # One value for every row (the plan), a value per row (an id) and the
    # model, already a group of its own, are not groups.
    assert set(attrs) == {"channel|chat", "channel|email"}
    chat = attrs["channel|chat"]
    assert chat["attr"] == "channel" and chat["attr_label"] == "Channel"
    assert chat["value"] == chat["label"] == "chat"
    assert chat["n"] == attrs["channel|email"]["n"] == 6


def test_the_rows_endpoint_filters_by_topic_and_attribute(
    auth_client, observe_project, sorted_run
):
    task, ids, refund, billing = sorted_run

    def rows(group):
        return _rows(auth_client, observe_project, task, group)

    assert rows(f"topic:{refund.id}") == sorted(ids[:7])
    assert rows(f"topic:{billing.id}") == sorted(ids[7:10])
    assert rows("topic:__other__") == sorted(ids[10:])
    chat = [unit_id for i, unit_id in enumerate(ids) if i % 2]
    assert rows("attr:channel|chat") == sorted(chat)
    for bad in ("topic:refunds", "attr:channel"):
        response = auth_client.get(
            ROWS,
            {
                "project_id": str(observe_project.id),
                "eval_task_id": str(task.id),
                "group": bad,
            },
        )
        assert response.status_code == 400, bad


def test_attribute_groups_hold_no_skill_file_read_evidence(
    auth_client, observe_project, sorted_run
):
    """A key whose values are never read back is no group and no filter, and
    each value is read without the evidence: one that reads as nothing is
    no group."""
    from tracer.models.topics import TopicSessionFact

    task, ids, refund, billing = sorted_run
    path = "/srv/skills/pdf-tools/SKILL.md"
    # Cut short, so nothing of it can be shown free of evidence.
    cut_short = '{"files_read": {"path": "' + path + '"'
    named = json.dumps({"name": "pdf-tools", "files_read": {"path": path}})
    for i, unit_id in enumerate(ids):
        fact = TopicSessionFact.no_workspace_objects.get(
            project=observe_project, unit="sessions", unit_id=unit_id
        )
        fact.attrs = {
            **fact.attrs,
            "fi.skill": "pdf-tools" if i % 2 else "csv-tools",
            "agent.fi.skill": named if i % 2 else cut_short,
        }
        fact.save(update_fields=["attrs"])

    s = _summary(auth_client, observe_project, task)

    attrs = {g["key"]: g for g in s["groups"]["attr"]}
    skill = 'agent.fi.skill|{"name": "pdf-tools"}'
    assert set(attrs) == {"channel|chat", "channel|email", skill}
    assert attrs[skill]["n"] == 6
    assert path not in json.dumps(s["groups"])
    response = auth_client.get(
        ROWS,
        {
            "project_id": str(observe_project.id),
            "eval_task_id": str(task.id),
            "group": "attr:fi.skill|pdf-tools",
        },
    )
    assert response.status_code == 400


def test_no_topic_groups_while_answering_or_with_topics_off(
    observe_project, yes_no, sorted_run
):
    task, *_ = sorted_run
    settled = _view(observe_project, task, [yes_no])
    assert set(summary_service.topic_groups(settled)) == {"topic", "attr"}
    answering = _view(observe_project, task, [yes_no], live=True)
    assert summary_service.topic_groups(answering) == {}
    by_user = _view(observe_project, task, [yes_no], unit="users")
    assert summary_service.topic_groups(by_user) == {}
    TopicConfig.no_workspace_objects.filter(project=observe_project).update(
        status=TopicConfigStatus.OFF
    )
    assert summary_service.topic_groups(settled) == {}


def test_no_topic_groups_or_filters_where_topics_is_off_or_unlicensed(
    auth_client, observe_project, yes_no, sorted_run, settings
):
    task, ids, refund, _ = sorted_run
    view = _view(observe_project, task, [yes_no])
    assert summary_service.topic_groups(view)

    def refused():
        response = auth_client.get(
            ROWS,
            {
                "project_id": str(observe_project.id),
                "eval_task_id": str(task.id),
                "group": f"topic:{refund.id}",
            },
        )
        return response.status_code == 400

    # Switched off for the organization.
    settings.TOPICS_TAB = False
    assert summary_service.topic_groups(view) == {}
    assert refused()
    # On, but without the topics entitlement.
    settings.TOPICS_TAB = True
    enterprise("instant_eval")
    assert summary_service.topic_groups(view) == {}
    assert refused()
