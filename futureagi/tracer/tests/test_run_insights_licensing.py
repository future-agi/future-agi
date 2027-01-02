"""Reports over a simulation run's calls are as locked as Observe's: every
route answers the Insights licence check first, before any database, Temporal
or agent call, and the stages refuse a calls report the same way."""

# ruff: noqa: F811 (fixtures are imported and used by name)

from __future__ import annotations

import re
import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from temporalio.exceptions import ApplicationError

from simulate import urls as simulate_urls
from tracer.models.insights import InsightConfig, InsightRun
from tracer.tests.run_insight_support import execution  # noqa: F401
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state,  # noqa: F401
    assert_refused,
    enterprise,
    oss,
)
from tracer.views._license import InsightsLicenseRequired

METHODS = ("get", "post", "put", "patch", "delete")


def run_routes():
    """Every (route, view) the simulate routes serve for a run's reports."""
    found = []
    for pattern in simulate_urls.urlpatterns:
        route = str(pattern.pattern)
        if "/insights/" in route:
            found.append((route, pattern.callback.view_class))
    return found


def endpoints(execution_id):
    found = []
    for route, view in run_routes():
        path = "/simulate/" + route.replace(
            "<uuid:test_execution_id>", str(execution_id)
        )
        path = re.sub(r"<uuid:\w+>", str(uuid.uuid4()), path)
        found.extend(
            (method, path, view) for method in METHODS if hasattr(view, method)
        )
    return found


def test_every_route_of_a_runs_reports_is_behind_the_insights_licence():
    routes = run_routes()
    # Configs (list, one), preview, estimate, runs, one run, its calls, ask.
    assert len(routes) == 8
    for route, view in routes:
        assert issubclass(view, InsightsLicenseRequired), route


@pytest.mark.django_db
def test_an_install_without_insights_refuses_every_route(auth_client, execution):
    oss()
    seen = 0
    for method, path, _ in endpoints(execution.id):
        response = getattr(auth_client, method)(path, {}, format="json")
        assert_refused(response, "insights", "EE_CODE_UNAVAILABLE")
        seen += 1
    assert seen == 10
    assert not InsightConfig.objects.exists()


@pytest.mark.django_db
def test_a_license_without_insights_refuses_every_route(auth_client, execution):
    enterprise("error_feed", "instant_eval")
    for method, path, _ in endpoints(execution.id):
        response = getattr(auth_client, method)(path, {}, format="json")
        assert_refused(response, "insights", "LICENSE_FEATURE_MISSING")


def test_the_denial_comes_before_any_database_temporal_or_agent_call():
    """No django_db here: with the database blocked and no Temporal or agent
    reachable, every route still answers the 402."""
    from rest_framework.test import APIRequestFactory, force_authenticate

    oss()
    user = SimpleNamespace(
        is_authenticated=True, organization=SimpleNamespace(id=uuid.uuid4())
    )
    factory = APIRequestFactory()
    seen = 0
    for route, view in run_routes():
        kwargs = {name: uuid.uuid4() for name in re.findall(r"<uuid:(\w+)>", route)}
        for method in METHODS:
            if not hasattr(view, method):
                continue
            request = getattr(factory, method)("/simulate/" + route)
            force_authenticate(request, user=user)
            response = view.as_view()(request, **kwargs)
            assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
            assert response.data["code"] == "EE_CODE_UNAVAILABLE"
            seen += 1
    assert seen == 10


@pytest.mark.django_db
def test_a_licensed_install_serves_the_runs_reports(auth_client, execution):
    enterprise("insights", "turing_models")
    response = auth_client.get(
        f"/simulate/v3/test-executions/{execution.id}/insights/configs/"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["configs"] == []


@pytest.mark.requires_ee
@pytest.mark.django_db
def test_a_stage_refuses_an_unlicensed_calls_report(execution):
    from tfc.temporal.insights import activities
    from tracer.services.simulation_project import ensure_simulation_project

    project = ensure_simulation_project(execution.agent_definition)
    config = InsightConfig.objects.create(
        project=project,
        organization=execution.run_test.organization,
        workspace=execution.run_test.workspace,
        name="r",
        unit="calls",
        lens="failures",
        question="Why?",
        sample_size=5,
        test_execution=execution,
    )
    run = InsightRun.objects.create(
        config=config,
        project=project,
        organization=config.organization,
        workspace=config.workspace,
        unit="calls",
        test_execution=execution,
    )
    ran = []
    stage = activities._licensed(lambda run_id: ran.append(run_id) or "ran")

    enterprise("insights", "turing_models")
    assert stage(str(run.id)) == "ran"

    oss()
    with pytest.raises(ApplicationError) as refused:
        stage(str(run.id))
    assert refused.value.non_retryable
    assert refused.value.type == "CapabilityDenied"
    assert refused.value.message == "Insights is not available."
    assert ran == [str(run.id)]
