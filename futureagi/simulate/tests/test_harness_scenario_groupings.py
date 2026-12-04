"""Additional server groupings: persona, source, added_by derived cleanly without migrations."""

from __future__ import annotations

import pytest

from simulate.models import EvidenceImport, EvidenceImportCase, HostedHarnessScenario
from simulate.services.harness_scenarios import GROUP_BY, index_scenarios
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_scenario_amend import SUITE, _job
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_drafts import (  # noqa: F401 - fixture
    versioning_on as versioning_on,
)
from simulate.tests.test_harness_versioning_rollback import _built

pytestmark = pytest.mark.django_db
JOBS_BASE = "/simulate/api/harness-jobs"


def test_run_results_shared_group_by_is_not_polluted():
    assert "persona" not in GROUP_BY
    assert "source" not in GROUP_BY
    assert "added_by" not in GROUP_BY


def test_group_by_persona_groups_matching_names_and_unmatched_to_ungrouped(
    user, workspace, auth_client
):
    job = _job(user, workspace, SUITE)
    index_scenarios(job, SUITE)
    rows = list(
        HostedHarnessScenario.no_workspace_objects.filter(job=job).order_by("number")
    )
    HostedHarnessScenario.no_workspace_objects.filter(id=rows[0].id).update(
        persona={"name": "Maya"}
    )
    HostedHarnessScenario.no_workspace_objects.filter(id=rows[1].id).update(
        persona={"name": "Maya"}
    )

    response = auth_client.get(
        f"{JOBS_BASE}/{job.id}/scenarios/", {"group_by": "persona"}
    )
    assert response.status_code == 200, response.content
    body = response.json()
    assert {"value": "persona", "label": "Persona"} in body["groupings"]
    assert {"value": "source", "label": "Source"} in body["groupings"]
    assert {"value": "added_by", "label": "Added by"} in body["groupings"]
    assert {one["name"]: one["total"] for one in body["groups"]} == {"Maya": 2}


def test_group_by_source_and_added_by_derive_from_imports_and_earliest_suite_version(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "grp-prov")
    first, second = _key(NAMES[0]), _key(NAMES[1])

    evidence = EvidenceImport.objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
        created_by=user,
    )
    HostedHarnessScenario.no_workspace_objects.filter(
        job=environment, scenario_key=first
    ).update(batch=None, provenance_source="", added_by=None, added_at=None)
    EvidenceImportCase.objects.create(
        evidence_import=evidence,
        position=0,
        source_id="tr-grp-1",
        scenario_key=first,
        status=EvidenceImportCase.Status.ADDED,
    )

    by_source = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/", {"group_by": "source"}
    )
    assert by_source.status_code == 200, by_source.content
    source_rows = {row["scenario_key"]: row for row in by_source.json()["results"]}
    assert source_rows[first]["provenance_source"] == "transcript"
    assert source_rows[first]["group"] == "transcript"
    assert source_rows[second]["provenance_source"] == "derived"
    assert source_rows[second]["group"] == "derived"

    by_added = auth_client.get(
        f"{JOBS_BASE}/{environment.id}/scenarios/", {"group_by": "added_by"}
    )
    assert by_added.status_code == 200, by_added.content
    added_rows = {row["scenario_key"]: row for row in by_added.json()["results"]}
    assert added_rows[first]["added_by"] == {"id": str(user.id), "name": user.name}
    assert added_rows[first]["group"] == user.name


def test_unversioned_scenarios_report_null_provenance_never_guessed(
    user, workspace, auth_client
):
    job = _job(user, workspace, SUITE)
    index_scenarios(job, SUITE)

    response = auth_client.get(
        f"{JOBS_BASE}/{job.id}/scenarios/", {"group_by": "source"}
    )
    assert response.status_code == 200, response.content
    body = response.json()
    for row in body["results"]:
        assert row["provenance_source"] is None
        assert row["added_by"] is None
        assert row["group"] == "Ungrouped"
