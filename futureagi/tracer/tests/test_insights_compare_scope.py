"""A before/after report keeps the two groups it compares.

A change explanation's Report starts a report on the days before and after
the change and names them as two groups (``scope.compare``): the days after
("Prompt v2.4") and the days before ("earlier versions"). The report and its
runs keep them with their scope, so the report page can show each
category's share in either group.
"""

import pytest
from rest_framework import status

from tracer.models.insights import InsightConfig, InsightRun
from tracer.tests.test_insights_api import RUNS, new_run_body
from tracer.tests.test_insights_api import insight_enabled as insight_enabled

AFTER = ["2026-11-24T22:00:00Z", "2026-12-02T00:00:00Z"]
BEFORE = ["2026-11-18T00:00:00Z", "2026-11-24T22:00:00Z"]
COMPARE = {
    "a": {"label": "Prompt v2.4", "window": AFTER},
    "b": {"label": "earlier versions", "window": BEFORE},
}


def _body(project, compare):
    body = new_run_body(project)
    body["scope"] = {**body["scope"], "compare": compare}
    return body


@pytest.mark.django_db
def test_a_before_after_report_keeps_its_two_groups(auth_client, observe_project):
    response = auth_client.post(RUNS, _body(observe_project, COMPARE), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    kept = {
        "a": {
            "label": "Prompt v2.4",
            "window": ["2026-11-24T22:00:00+00:00", "2026-12-02T00:00:00+00:00"],
        },
        "b": {
            "label": "earlier versions",
            "window": ["2026-11-18T00:00:00+00:00", "2026-11-24T22:00:00+00:00"],
        },
    }
    assert InsightConfig.objects.get(id=result["config_id"]).scope["compare"] == kept
    assert InsightRun.objects.get(id=result["run_id"]).scope["compare"] == kept
    # The report page reads them with the run.
    detail = auth_client.get(f"{RUNS}{result['run_id']}/").json()["result"]
    assert detail["scope"]["compare"] == kept


@pytest.mark.django_db
@pytest.mark.parametrize(
    "compare, said",
    [
        (
            {**COMPARE, "a": {"label": "Prompt v2.4", "window": AFTER[::-1]}},
            "end before they start",
        ),
        (
            {**COMPARE, "b": {"label": "earlier", "window": ["soon", "later"]}},
            "ISO times",
        ),
        ({"a": COMPARE["a"]}, "required"),
    ],
)
def test_groups_that_cannot_be_read_are_refused(
    auth_client, observe_project, compare, said
):
    response = auth_client.post(RUNS, _body(observe_project, compare), format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert said in response.content.decode()
    assert not InsightConfig.objects.filter(project=observe_project).exists()


@pytest.mark.django_db
def test_a_report_without_groups_keeps_none(auth_client, observe_project):
    response = auth_client.post(RUNS, new_run_body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    run = InsightRun.objects.get(id=response.json()["result"]["run_id"])
    assert "compare" not in run.scope
