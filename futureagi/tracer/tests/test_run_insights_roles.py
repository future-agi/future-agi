"""Workspace roles on reports over a simulation run's calls: a Workspace Viewer
reads a run's reports and is refused every route that writes or prices one,
with the named refusal the simulation routes give (what a Viewer tried and
who can do it), before any handler runs. A Workspace Member is let through.

The clients sign in for real, so the authentication class's write check runs
as it does in the app (the forced-auth fixture skips it).
"""

# ruff: noqa: F811 (fixtures are imported and used by name)

from __future__ import annotations

import pytest
from rest_framework import status

from tracer.models.insights import InsightConfig, InsightRun
from tracer.tests.run_insight_support import execution  # noqa: F401
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state,  # noqa: F401
)
from tracer.tests.test_instant_eval_insights_roles import (  # noqa: F401
    licensed,
    member,
    viewer,
)
from tracer.tests.test_run_insights_licensing import endpoints
from tracer.views import insights as insight_views  # noqa: F401

pytestmark = pytest.mark.django_db

# What a Viewer is told for each write, by route and method.
ACTIONS = {
    ("post", "insights/configs/"): "save a report on calls",
    ("delete", "insights/configs/"): "delete a report on calls",
    ("post", "insights/preview/"): "preview a report on calls",
    ("post", "insights/estimate/"): "price a report on calls",
    ("post", "insights/runs/"): "run a report on calls",
    ("post", "ask/"): "ask about a report on calls",
}


def _action(method, path):
    for (verb, tail), action in ACTIONS.items():
        if method == verb and path.endswith(tail):
            return action
    if method == "delete" and "/insights/configs/" in path:
        return ACTIONS[("delete", "insights/configs/")]
    return None


def _writes(execution):
    return [
        (method, path) for method, path, _ in endpoints(execution.id) if method != "get"
    ]


def _written():
    return InsightConfig.objects.count(), InsightRun.objects.count()


def test_a_viewer_is_refused_every_write_and_told_what_it_tried(viewer, execution):
    before = _written()
    writes = _writes(execution)
    # Save and delete a config, preview, price, launch, ask.
    assert len(writes) == 6
    for method, path in writes:
        response = getattr(viewer, method)(path, {}, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN, (method, path)
        assert response.data["code"] == "viewer_read_only", (method, path)
        action = _action(method, path)
        assert action and response.data["action"] == action, (method, path)
        assert response.data["detail"].startswith(f"Viewers can't {action}.")
    assert _written() == before


def test_a_viewer_reads_a_runs_reports(viewer, execution):
    reads = [
        (method, path) for method, path, _ in endpoints(execution.id) if method == "get"
    ]
    # Configs, one config, one report, its calls.
    assert len(reads) == 4
    for method, path in reads:
        response = viewer.get(path)
        # Each reaches its handler: a 200, or its own answer to these ids.
        assert response.status_code != status.HTTP_403_FORBIDDEN, (method, path)


def test_a_member_reaches_every_handler(member, execution):
    for method, path, _ in endpoints(execution.id):
        response = getattr(member, method)(path, {}, format="json")
        assert response.status_code != status.HTTP_403_FORBIDDEN, (method, path)
        assert response.data.get("code") != "viewer_read_only", (method, path)
