"""Split by: POST /tracer/topics/split/ (E14) and POST
/tracer/topics/split/suggest/ (E15).

Both need the topics entitlement, answer 404 while Topics is off, read only
the caller's projects and are open to Viewers (reads in a POST body). A
report run is read only when it is a finished run of the same project. Hub
filters resolve through scope.matching_unit_ids: filters the server can't
read answer 400, a population that can't be read right now 503.
Suggestions are cached for 10 minutes.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from django.core.cache import cache
from rest_framework import status

from tracer.models.insights import InsightConfig, InsightRun
from tracer.serializers.topics_split import SplitPropertySerializer
from tracer.services import instant_eval_rows
from tracer.services.topics import scope as topic_scope
from tracer.services.topics import split as split_service
from tracer.tests._topics import elsewhere, switch_on, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE

pytestmark = pytest.mark.django_db

SPLIT = "/tracer/topics/split/"
SUGGEST = "/tracer/topics/split/suggest/"
PLAN_TIER = {"key": "plan_tier", "type": "attribute", "value_type": "string"}
# The filter shape the Topics config tests already send.
FILTER = {
    "column_id": "status",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "ERROR",
    },
}
CANNED = {
    "property": {
        "key": "plan_tier",
        "label": "plan_tier",
        "type": "attribute",
        "value_type": "string",
        "kind": "enum",
        "distinct": 2,
    },
    "rule": "last_root_span",
    "note": None,
    "values": [],
    "rows": [],
    "quiet_count": 0,
    "sessions_total": 0,
    "floor": 100,
    "blocked": None,
}


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    cache.clear()
    return settings


def split(client, project, **body):
    payload = {"project_id": str(project.id), "property": PLAN_TIER, **body}
    return client.post(SPLIT, payload, format="json")


def suggest(client, project, **body):
    return client.post(SUGGEST, {"project_id": str(project.id), **body}, format="json")


def report_run(project, **fields):
    config = InsightConfig.objects.create(
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        name="Usage",
        question="What do users want?",
        lens="usage",
        unit="sessions",
    )
    values = {
        "config": config,
        "project": project,
        "organization": project.organization,
        "workspace": project.workspace,
        "unit": "sessions",
        "status": "completed",
        "scope": {"window": ["2026-12-01T00:00:00Z", "2026-12-08T00:00:00Z"]},
        "result": {"categories": []},
    }
    values.update(fields)
    return InsightRun.objects.create(**values)


@pytest.fixture
def canned(monkeypatch):
    calls = []

    def fake_split(project, **kwargs):
        calls.append({"project": project, **kwargs})
        return dict(CANNED)

    monkeypatch.setattr(split_service, "split", fake_split)
    return calls


# ── Gates, roles and scoping ────────────────────────────────────────────────
def test_both_routes_are_not_found_while_topics_is_off(
    auth_client, observe_project, topics_on, canned
):
    topics_on.TOPICS_TAB = False
    assert split(auth_client, observe_project).status_code == 404
    assert suggest(auth_client, observe_project).status_code == 404
    assert canned == []


def test_both_routes_need_the_entitlement(auth_client, observe_project, canned):
    enterprise()
    for response in (
        split(auth_client, observe_project),
        suggest(auth_client, observe_project),
    ):
        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED, (
            response.content
        )
    assert canned == []


def test_a_viewer_may_split_and_read_suggestions(
    organization, workspace, observe_project, canned, monkeypatch
):
    monkeypatch.setattr(split_service, "suggest", lambda project, **kwargs: [])
    client = viewer(organization, workspace)
    assert split(client, observe_project).status_code == status.HTTP_200_OK
    assert suggest(client, observe_project).status_code == status.HTTP_200_OK


def test_a_project_the_caller_cannot_read_is_not_found(
    auth_client, organization, user, canned
):
    other = elsewhere(organization, user)
    response = split(auth_client, other)
    assert response.status_code == 404
    assert canned == []


def test_a_report_split_needs_a_run(auth_client, observe_project, canned):
    response = split(auth_client, observe_project, source="insights_report")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert canned == []


def test_a_run_of_another_project_is_not_found(
    auth_client, observe_project, organization, user, canned
):
    run = report_run(elsewhere(organization, user))
    response = split(
        auth_client, observe_project, source="insights_report", run_id=str(run.id)
    )
    assert response.status_code == 404
    assert "Report run not found" in str(response.content)
    unfinished = report_run(observe_project, status="running")
    response = split(
        auth_client,
        observe_project,
        source="insights_report",
        run_id=str(unfinished.id),
    )
    assert response.status_code == 404
    assert canned == []


def test_a_report_split_reads_the_runs_window(auth_client, observe_project, canned):
    run = report_run(observe_project)
    response = split(
        auth_client, observe_project, source="insights_report", run_id=str(run.id)
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    (call,) = canned
    assert call["source"] == "insights_report"
    assert call["run_id"] == str(run.id)
    assert call["window"] == (
        datetime(2026, 12, 1, tzinfo=UTC),
        datetime(2026, 12, 8, tzinfo=UTC),
    )
    assert call["unit_ids"] is None


# ── Validation, shapes and filters ──────────────────────────────────────────
def test_a_property_needs_a_key(auth_client, observe_project, canned):
    response = split(auth_client, observe_project, property={**PLAN_TIER, "key": ""})
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert canned == []


@pytest.mark.parametrize("key", ["fi.skill.files_read.path", "fi.skill"])
def test_a_skill_file_read_key_cannot_be_the_split_key(key):
    serializer = SplitPropertySerializer(data={**PLAN_TIER, "key": key})

    assert not serializer.is_valid()
    assert serializer.errors == {"key": [RESERVED_KEY_MESSAGE]}


@pytest.mark.parametrize("kind", ["annotation", "eval"])
def test_an_annotation_or_eval_named_fi_skill_is_accepted(kind):
    # Its values are read from its own keys, never from a span attribute.
    serializer = SplitPropertySerializer(
        data={**PLAN_TIER, "key": "fi.skill", "type": kind}
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["key"] == "fi.skill"


@pytest.mark.parametrize("key", ["fi.skill.files_read.path", "fi.skill"])
def test_a_split_by_a_skill_file_read_key_is_refused(
    auth_client, observe_project, canned, key
):
    response = split(auth_client, observe_project, property={**PLAN_TIER, "key": key})
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert canned == []


def test_start_must_come_before_end(auth_client, observe_project, canned):
    response = split(
        auth_client,
        observe_project,
        start="2026-12-08T00:00:00Z",
        end="2026-12-01T00:00:00Z",
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert canned == []


def test_a_split_answers_the_contract_shape(auth_client, observe_project):
    response = split(auth_client, observe_project)
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert set(result) == {
        "property",
        "rule",
        "note",
        "values",
        "rows",
        "other",
        "quiet_count",
        "sessions_total",
        "floor",
        "blocked",
    }
    # No facts yet: nothing is recorded for the property.
    assert result["blocked"]["reason"] == "no_values"
    assert result["floor"] == 100


def test_the_lens_and_measure_default(auth_client, observe_project, canned):
    split(auth_client, observe_project)
    split(auth_client, observe_project, lens="short")
    assert [(c["lens"], c["measure_id"]) for c in canned] == [
        ("want", "resolution_rate"),
        ("short", "ended_badly"),
    ]
    assert canned[0]["prop"]["key"] == "plan_tier"


def test_filters_narrow_through_the_scope(
    auth_client, observe_project, canned, monkeypatch
):
    seen = []

    def matching_unit_ids(project_id, unit, filters, window, limit=50000):
        seen.append((project_id, unit, filters))
        return {"s-1", "s-2"}

    monkeypatch.setattr(topic_scope, "matching_unit_ids", matching_unit_ids)
    response = split(auth_client, observe_project, filters=[FILTER])
    assert response.status_code == status.HTTP_200_OK, response.content
    assert seen and seen[0][0] == str(observe_project.id)
    assert seen[0][1] == "sessions"
    assert canned[0]["unit_ids"] == {"s-1", "s-2"}
    assert canned[0]["filters"] and canned[0]["filters"][0]["column_id"] == "status"


def test_filters_that_cannot_be_read_answer_503(
    auth_client, observe_project, canned, monkeypatch
):
    def unavailable(*args, **kwargs):
        raise instant_eval_rows.PopulationUnavailable("busy")

    monkeypatch.setattr(topic_scope, "matching_unit_ids", unavailable)
    for response in (
        split(auth_client, observe_project, filters=[FILTER]),
        suggest(auth_client, observe_project, filters=[FILTER]),
    ):
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "filters_unavailable"
    assert canned == []


def test_filters_the_server_cannot_read_answer_400(
    auth_client, observe_project, canned, monkeypatch
):
    def unreadable(*args, **kwargs):
        raise topic_scope.ScopeUnavailable("These filters can't be read on the server.")

    monkeypatch.setattr(topic_scope, "matching_unit_ids", unreadable)
    response = split(auth_client, observe_project, filters=[FILTER])
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["code"] == "filters_unreadable"
    assert canned == []


def test_suggestions_are_cached(auth_client, observe_project, monkeypatch):
    calls = []
    item = {
        "key": "prompt_version",
        "label": "Prompt version",
        "type": "system",
        "value_type": "string",
        "gap": -0.36,
        "gap_label": "↓36",
        "topic_id": str(uuid.uuid4()),
        "why": "Prompt version = v2.4 is 36 points lower on Refund status",
        "top": True,
    }

    def fake_suggest(project, **kwargs):
        calls.append(kwargs)
        return [item]

    monkeypatch.setattr(split_service, "suggest", fake_suggest)
    body = {"start": "2026-12-01T00:00:00Z", "end": "2026-12-08T00:00:00Z"}
    first = suggest(auth_client, observe_project, **body)
    second = suggest(auth_client, observe_project, **body)

    assert first.status_code == status.HTTP_200_OK, first.content
    # Beside them, New grouping's picks found in the project's data and the
    # attributes its units hold: none here, as no unit has been read, which
    # is every key they hold (kept with the cached answer too).
    shown = {
        "suggested": [item],
        "groupings": [],
        "attributes": [],
        "attributes_whole": True,
    }
    assert first.json()["result"] == shown
    assert second.json()["result"] == shown
    assert len(calls) == 1
    assert calls[0]["measure_id"] == "resolution_rate"
    assert calls[0]["topic_id"] is None

    other = suggest(auth_client, observe_project, measure="escalation_rate", **body)
    assert other.status_code == status.HTTP_200_OK
    assert len(calls) == 2


def test_suggestions_on_my_annotations_are_the_callers_own(
    auth_client, observe_project, organization, workspace, user, monkeypatch
):
    """Two people ask with the same filter: what was worked out on the
    sessions one of them annotated is never answered to the other."""
    asked: list = []

    def matching_unit_ids(project_id, unit, filters, window, limit=None):
        (item,) = filters
        asked.append(item["filter_config"].get("user_id"))
        return {f"annotated-by-{asked[-1]}"}

    def fake_suggest(project, *, unit_ids, **kwargs):
        (unit_id,) = unit_ids
        return [
            {
                "key": unit_id,
                "label": unit_id,
                "type": "attribute",
                "value_type": "string",
                "gap": -0.36,
                "gap_label": "↓36",
                "topic_id": str(uuid.uuid4()),
                "why": "36 points lower",
                "top": True,
            }
        ]

    monkeypatch.setattr(topic_scope, "matching_unit_ids", matching_unit_ids)
    monkeypatch.setattr(split_service, "suggest", fake_suggest)
    body = {
        "start": "2026-12-01T00:00:00Z",
        "end": "2026-12-08T00:00:00Z",
        "filters": [
            {
                "column_id": "my_annotations",
                "filter_config": {
                    "col_type": "ANNOTATION",
                    "filter_type": "boolean",
                    "filter_op": "equals",
                    "filter_value": True,
                },
            }
        ],
    }
    keys = []
    for client in (auth_client, viewer(organization, workspace), auth_client):
        response = suggest(client, observe_project, **body)
        assert response.status_code == status.HTTP_200_OK, response.content
        keys.append(response.json()["result"]["suggested"][0]["key"])

    # One read each; the first person's second look is their kept answer.
    assert len(asked) == 2 and asked[0] == str(user.id)
    assert asked[1] not in (None, "", str(user.id))
    assert keys == [f"annotated-by-{asked[n]}" for n in (0, 1, 0)]


def test_prompt_version_has_one_name_in_split_by_filters_and_all_projects():
    labels = {column: label for column, label, _, _ in topic_scope.ORG_FIELDS}
    pinned = {
        "column_id": "prompt_version",
        "filter_config": {"filter_op": "equals", "filter_value": "v2.4"},
    }
    assert labels["prompt_version"] == "Prompt version"
    assert split_service.property_label("prompt_version") == "Prompt version"
    assert topic_scope.describe_filters([pinned]) == "Prompt version is v2.4"
