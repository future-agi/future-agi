"""Requests and a saved metric for tests of the derived metric API."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from tracer.models.derived_metric import DerivedMetric, DerivedMetricVersion

ROOT = "/tracer/derived-metrics/"
RUNS = "/tracer/derived-metric-runs/"


def body(project):
    return {
        "project_id": str(project.id),
        "name": "Resolution ratio",
        "description": "Persisted test metric",
        "formula": "ratio(resolved == 1 and escalated == 0, resolved >= 0)",
        "selection_unit": "session",
        "weighting": "none",
        "cohort_key": "region",
        "filters": [],
        "inputs": [
            {
                "alias": key,
                "source": "span",
                "field": "attribute_number",
                "attribute_key": key,
                "reducer": "latest",
            }
            for key in ["resolved", "escalated"]
        ],
    }


def run_body():
    now = timezone.now().replace(microsecond=0)
    return {
        "window_start": (now - timedelta(days=1)).isoformat(),
        "window_end": now.isoformat(),
        "filters": [],
        "idempotency_key": str(uuid4()),
    }


@pytest.fixture
def saved(
    auth_client, observe_project, enabled_metrics, retained_metrics_source_policy
):
    response = auth_client.post(ROOT, body(observe_project), format="json")
    assert response.status_code == 201, response.data
    # A fresh create remains a draft until the refresh writer completes its
    # backfill; these tests start with a completed active definition.
    definition = DerivedMetricVersion.objects.get(
        metric_id=response.data["id"], version=1
    )
    DerivedMetricVersion.objects.filter(pk=definition.pk).update(
        backfill_status="complete"
    )
    DerivedMetric.activate_version(
        response.data["id"], definition.id, expected_active_id=None
    )
    return auth_client.get(f"{ROOT}{response.data['id']}/").data
