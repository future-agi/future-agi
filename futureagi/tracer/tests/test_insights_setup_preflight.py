"""A report the install can't run is never offered: the estimate says why
(``setup_problem``) before Run report is clicked, and a run started anyway
is refused with the same reason before anything is saved, instead of failing
in its first step a few seconds later.

Only what is known without asking Future AGI's managed service counts:
managed (Turing) models on an install with no license key. The agent engine
reads on its own models, and a deployment's own models never need a key.
"""

import pytest
from rest_framework import status

from ee.agenthub.insights import agent, llm
from tracer.models.insights import InsightConfig, InsightRun
from tracer.tests.test_insights_api import RUNS, new_run_body
from tracer.tests.test_insights_api import insight_enabled as insight_enabled
from tracer.views import insights as views

ESTIMATE = "/tracer/insights/estimate/"
NO_KEY = llm._MANAGED_REFUSALS["NO_ENTERPRISE_LICENSE"]


@pytest.fixture
def license_key(settings, monkeypatch):
    """Sets the install's license key ("" for none), in settings and in the
    environment it falls back to."""

    def use(value):
        settings.EE_LICENSE_KEY = value
        if value:
            monkeypatch.setenv("EE_LICENSE_KEY", value)
        else:
            monkeypatch.delenv("EE_LICENSE_KEY", raising=False)

    return use


@pytest.fixture
def managed(monkeypatch):
    """The built-in engine on Future AGI's managed models."""
    monkeypatch.setattr(agent, "enabled", lambda: False)
    monkeypatch.setattr(llm, "_managed", lambda model: True)


def _handed_estimate(client, project):
    return client.post(
        ESTIMATE,
        {
            "project_id": str(project.id),
            "unit": "sessions",
            "population_size": 30,
            "sample_size": 10,
        },
        format="json",
    )


def test_managed_models_with_no_license_key_cannot_run(managed, license_key):
    license_key("")
    refused = llm.setup_refusal()
    assert isinstance(refused, llm.InsightModelSetupError)
    assert refused.code == llm.LICENSE
    assert str(refused) == NO_KEY
    # With a key, whether the service accepts it is learnt when a run asks.
    license_key("a-license")
    assert llm.setup_refusal() is None


def test_a_deployments_own_models_need_no_key(monkeypatch, license_key):
    license_key("")
    monkeypatch.setattr(llm, "_managed", lambda model: False)
    assert llm.setup_refusal() is None


def test_the_agent_engine_is_never_held_to_the_built_in_models(monkeypatch):
    monkeypatch.setattr(agent, "enabled", lambda: True)
    monkeypatch.setattr(
        llm, "setup_refusal", lambda: pytest.fail("the agent's models are its own")
    )
    assert views._setup_problem() is None


def test_a_preflight_that_cannot_tell_lets_the_run_try(monkeypatch):
    monkeypatch.setattr(agent, "enabled", lambda: False)

    def broken():
        raise RuntimeError("settings unreadable")

    monkeypatch.setattr(llm, "setup_refusal", broken)
    assert views._setup_problem() is None


@pytest.mark.django_db
def test_the_estimate_says_why_no_report_can_run(
    auth_client, observe_project, managed, license_key
):
    license_key("")
    response = _handed_estimate(auth_client, observe_project)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["setup_problem"] == {
        "code": "license",
        "message": NO_KEY,
    }
    license_key("a-license")
    response = _handed_estimate(auth_client, observe_project)
    assert response.json()["result"]["setup_problem"] is None


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["ask", "draft", "preview"])
def test_a_follow_up_estimate_says_why_it_cannot_be_answered(
    auth_client, observe_project, managed, license_key, action
):
    """A report's follow-up question (and a draft or preview) reads the same
    built-in models as a run, so its estimate carries the same reason, and
    the composer can say so before a question fails."""
    license_key("")
    body = {"project_id": str(observe_project.id), "action": action}
    response = auth_client.post(ESTIMATE, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["setup_problem"] == {
        "code": "license",
        "message": NO_KEY,
    }
    license_key("a-license")
    response = auth_client.post(ESTIMATE, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["setup_problem"] is None


@pytest.mark.django_db
def test_a_run_started_anyway_is_refused_before_anything_is_saved(
    auth_client, observe_project, managed, license_key, insight_enabled
):
    license_key("")
    response = auth_client.post(RUNS, new_run_body(observe_project), format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    body = response.json()
    assert body["code"] == "license"
    assert body["message"] == NO_KEY
    assert not InsightConfig.objects.filter(project=observe_project).exists()
    assert not InsightRun.objects.exists()
    assert insight_enabled == []
    # A licensed install starts it as before.
    license_key("a-license")
    started = auth_client.post(RUNS, new_run_body(observe_project), format="json")
    assert started.status_code == status.HTTP_200_OK, started.content
