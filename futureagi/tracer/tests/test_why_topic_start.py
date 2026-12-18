"""Starting an explanation of one topic's measure, as the Why page's topic
menus and "Explain a number" start one: which measures a live topic takes,
what the saved request keeps, and asking a filtered topic again through
``filters_from``, which copies the filters on the server so the page never
holds their values.
"""

import json
from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.topics import Topic
from tracer.models.why import RELEASE, WhyExplanation
from tracer.tests._topics import live, topic
from tracer.tests.test_why_markers import (
    VIEWER,
    WRITE_REFUSED,
    _marker,
    _member,
    _project_in,
    _session,
)
from tracer.tests.test_why_topic_series import URL, _request
from tracer.tests.test_why_topic_series import enabled as enabled

pytestmark = pytest.mark.django_db

SESSION = "11111111-0000-4000-8000-000000000001"


def _session_filter(value=SESSION):
    """One shared session filter, as the topic page sends it."""
    return [
        {
            "column_id": "session_id",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": value,
            },
        }
    ]


@pytest.fixture
def subject(observe_project):
    live(observe_project)
    return topic(observe_project, "Refund status")


def _start(client, body):
    return client.post(URL, body, format="json")


def _row(response) -> WhyExplanation:
    assert response.status_code == 200, response.content
    return WhyExplanation.no_workspace_objects.get(pk=response.json()["result"]["id"])


def _count(project) -> int:
    return WhyExplanation.no_workspace_objects.filter(project=project).count()


def _with_measure(body, measure):
    return {**body, "metric": {**body["metric"], "id": measure}}


def _saved(project, request):
    """An explanation of ``project`` asked as ``request``, made directly."""
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        request=request,
    )


# ─── Which measures a live topic takes ───────────────────────────────────────
def test_a_live_topic_starts_on_its_own_measures_and_keeps_its_scope(
    auth_client, observe_project, subject, eval_template
):
    eval_template.config = {"output": "Pass/Fail"}
    eval_template.save(update_fields=["config"])
    check = CustomEvalConfig.objects.create(
        name="Was it saved?", project=observe_project, eval_template=eval_template
    )
    body = _request(observe_project, subject.pk)
    for measure in ("resolution_rate", "escalation_rate", f"eval:{check.pk}"):
        row = _row(_start(auth_client, _with_measure(body, measure)))
        assert row.request["metric"]["id"] == measure
        assert row.request["scope"] == {
            "topic_id": str(subject.pk),
            "lens": "want",
            "name": "Refund status",
        }
        assert row.request["window"]["bucket"] == "day"
    assert _count(observe_project) == 3


def test_the_same_topic_question_again_is_the_same_explanation(
    auth_client, observe_project, subject
):
    body = _request(observe_project, subject.pk)
    first = _row(_start(auth_client, body))
    again = _row(_start(auth_client, body))
    assert again.pk == first.pk
    assert _count(observe_project) == 1


@pytest.mark.parametrize("measure", ["thumbs_down_rate", "attr:plan_tier"])
def test_a_measure_a_topic_cannot_explain_answers_404(
    auth_client, observe_project, subject, measure
):
    body = _with_measure(_request(observe_project, subject.pk), measure)
    assert _start(auth_client, body).status_code == 404
    assert _count(observe_project) == 0


def test_an_inactive_topic_or_another_lens_answers_404(
    auth_client, observe_project, subject
):
    body = _request(observe_project, subject.pk)
    wrong_lens = {**body, "metric": {**body["metric"], "lens": "short"}}
    assert _start(auth_client, wrong_lens).status_code == 404
    Topic.no_workspace_objects.filter(pk=subject.pk).update(status="hidden")
    assert _start(auth_client, body).status_code == 404
    assert _count(observe_project) == 0


def test_a_live_topic_compares_around_a_release(auth_client, observe_project, subject):
    at = (timezone.now() - timedelta(days=3)).replace(microsecond=0)
    release = _marker(observe_project, name="v1.4.2", at=at)
    assert release.kind == RELEASE
    body = {
        **_request(observe_project, subject.pk),
        "compare": "before_marker",
        "marker_id": str(release.pk),
    }
    row = _row(_start(auth_client, body))
    assert row.request["compare"]["mode"] == "before_marker"
    assert row.request["compare"]["marker_id"] == str(release.pk)
    assert row.request["scope"]["topic_id"] == str(subject.pk)


# ─── Asking a filtered topic again ───────────────────────────────────────────
def test_filters_from_copies_the_source_explanations_filters(
    auth_client, observe_project, subject
):
    body = _request(observe_project, subject.pk)
    source = _row(_start(auth_client, {**body, "topic_filters": _session_filter()}))
    kept = source.request["scope"]["topic_filters"]
    assert kept[0]["filter_config"]["filter_value"] == SESSION

    # Another measure of the same topic, with the filters copied, not sent.
    again = {**_with_measure(body, "escalation_rate"), "filters_from": str(source.pk)}
    row = _row(_start(auth_client, again))
    assert row.pk != source.pk
    assert row.request["scope"]["topic_filters"] == kept
    assert row.request["metric"]["id"] == "escalation_rate"
    # The page still reads only how many there are.
    detail = auth_client.get(f"{URL}{row.pk}/").json()["result"]
    assert detail["request"]["scope"]["filter_count"] == 1
    assert SESSION not in json.dumps(detail)

    # Asked again the same way, it is the same explanation.
    assert _row(_start(auth_client, again)).pk == row.pk
    assert _count(observe_project) == 2


def test_filters_from_an_unfiltered_explanation_asks_the_whole_topic(
    auth_client, observe_project, subject
):
    body = _request(observe_project, subject.pk)
    source = _row(_start(auth_client, body))
    again = {**_with_measure(body, "escalation_rate"), "filters_from": str(source.pk)}
    row = _row(_start(auth_client, again))
    assert "topic_filters" not in row.request["scope"]


@pytest.mark.parametrize(
    "case", ["run_id", "before_marker", "topic_filters", "system_metric"]
)
def test_filters_from_is_refused_where_filters_do_not_apply(
    auth_client, observe_project, subject, case
):
    body = _request(observe_project, subject.pk)
    source = _row(_start(auth_client, {**body, "topic_filters": _session_filter()}))
    asked = {**_with_measure(body, "escalation_rate"), "filters_from": str(source.pk)}
    if case == "run_id":
        asked["metric"] = {**asked["metric"], "run_id": str(uuid4())}
    elif case == "before_marker":
        asked.update(compare="before_marker", marker_id=str(uuid4()))
    elif case == "topic_filters":
        asked["topic_filters"] = _session_filter()
    else:
        asked["metric"] = {"type": "system_metric", "id": "error_rate"}
    response = _start(auth_client, asked)
    assert response.status_code == 400, response.content
    assert "filters_from" in response.content.decode()
    assert _count(observe_project) == 1


def test_filters_from_another_project_or_an_unknown_one_answers_404(
    auth_client, observe_project, organization, workspace, subject
):
    elsewhere = _project_in(organization, workspace, "Next door")
    theirs = _saved(elsewhere, {"scope": {"topic_filters": _session_filter()}})
    body = _request(observe_project, subject.pk)
    for source_id in (theirs.pk, uuid4()):
        response = _start(auth_client, {**body, "filters_from": str(source_id)})
        assert response.status_code == 404, response.content
    assert _count(observe_project) == 0


def test_filters_from_refuses_filters_that_no_longer_validate(
    auth_client, observe_project, subject
):
    unreadable = {"scope": {"topic_filters": [{"column_id": "session_id"}]}}
    source = _saved(observe_project, unreadable)
    body = {**_request(observe_project, subject.pk), "filters_from": str(source.pk)}
    response = _start(auth_client, body)
    assert response.status_code == 400, response.content
    assert _count(observe_project) == 1


def test_a_viewer_cannot_ask_a_topic_again(
    organization, workspace, observe_project, subject
):
    person = _member(organization, workspace, **VIEWER)
    viewer = _session(person, organization, workspace)
    source = _saved(observe_project, {"scope": {"topic_filters": _session_filter()}})
    body = {**_request(observe_project, subject.pk), "filters_from": str(source.pk)}
    refused = _start(viewer, body)
    assert refused.status_code == 403, refused.content
    assert WRITE_REFUSED in str(refused.data)
    assert _count(observe_project) == 1
