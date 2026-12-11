"""Scenario actions treat a stale job placeholder as not found."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from simulate.services.harness_provider import HostedHarnessProvider


@pytest.mark.parametrize("action", ["list_scenarios", "scenario_coverage"])
def test_scenario_reads_return_not_found_for_a_malformed_job_id(action):
    request = SimpleNamespace(organization=uuid4(), workspace=uuid4())
    response = getattr(HostedHarnessProvider(), action)(request, "not-a-job")

    assert response.status_code == 404
    assert response.data == {"detail": "Not found"}
