"""The scenarios list carries the suite and tags a person gave each scenario when
an import added it (HarnessScenarioLabel), and groups by them."""

from __future__ import annotations

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from model_hub.models.ai_model import AIModel
from simulate.models import HarnessScenarioLabel
from simulate.tests.test_harness_environment_detail_fields import _environment
from tfc.tests.app_rollback import detach_apps, unapply_app_from
from tracer.models.project import Project

pytestmark = pytest.mark.django_db


def _label(job, key, suite="", tags=()):
    HarnessScenarioLabel.objects.create(
        organization_id=job.organization_id,
        workspace_id=job.workspace_id,
        environment=job,
        scenario_key=key,
        suite=suite,
        tags=list(tags),
    )


def _page(auth_client, job, group_by):
    response = auth_client.get(
        f"/simulate/api/harness-jobs/{job.id}/scenarios/", {"group_by": group_by}
    )
    assert response.status_code == 200, response.content
    return response.json()


def test_rows_carry_their_suite_and_tags(auth_client, organization, workspace):
    job = _environment(organization, workspace, "labels-rows")
    _label(job, "held", suite="Refunds", tags=["billing", "p1"])

    rows = {row["scenario_key"]: row for row in _page(auth_client, job, "")["results"]}

    assert (rows["held"]["suite"], rows["held"]["tags"]) == (
        "Refunds",
        ["billing", "p1"],
    )
    assert (rows["plain"]["suite"], rows["plain"]["tags"]) == ("", [])


def test_the_list_groups_by_suite(auth_client, organization, workspace):
    job = _environment(organization, workspace, "labels-suite")
    _label(job, "held", suite="Refunds")

    body = _page(auth_client, job, "suite")

    assert {(one["name"], one["count"], one["total"]) for one in body["groups"]} == {
        ("Refunds", 1, 1),
        ("Ungrouped", 1, 1),
    }
    assert {"value": "suite", "label": "Suite"} in body["groupings"]


def test_a_scenario_sits_under_each_of_its_tags(auth_client, organization, workspace):
    job = _environment(organization, workspace, "labels-tags")
    _label(job, "held", tags=["billing", "p1"])

    body = _page(auth_client, job, "tag")

    assert sorted((row["scenario_key"], row["group"]) for row in body["results"]) == [
        ("held", "billing"),
        ("held", "p1"),
        ("plain", "Ungrouped"),
    ]
    assert {one["name"]: one["total"] for one in body["groups"]} == {
        "billing": 1,
        "p1": 1,
        "Ungrouped": 1,
    }


PREVIOUS = ("simulate", "0136_merge_call_snapshot_costs_and_source_review")
CURRENT = ("simulate", "0137_evidence_import_batches_and_review")


@pytest.mark.django_db(transaction=True)
def test_cases_from_before_batches_read_as_read_and_new_ones_as_unread(
    organization, workspace
):
    """A case made before batches read its source when its import was made: the
    migration gives it ``{}``. A case made after it starts null, read when its
    batch drafts."""
    job = _environment(organization, workspace, "labels-parts")
    project = Project.objects.create(
        name="Support agent",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    executor = MigrationExecutor(connection)
    original_targets = executor.loader.graph.leaf_nodes()
    state = None
    try:
        state = unapply_app_from(executor, CURRENT)
        old = state.apps
        made = old.get_model("simulate", "EvidenceImport").objects.create(
            organization_id=organization.id,
            workspace_id=workspace.id,
            environment_id=job.id,
            project_id=project.id,
            source_kind="session",
        )
        existing = old.get_model("simulate", "EvidenceImportCase").objects.create(
            evidence_import_id=made.id, position=0, source_id="before"
        )

        executor.loader.build_graph()
        step_state, state = detach_apps(state), None
        state = executor.migrate([CURRENT], state=step_state)
        migrated_case = state.apps.get_model("simulate", "EvidenceImportCase")

        assert migrated_case.objects.get(id=existing.id).parts == {}
        new = migrated_case.objects.create(
            evidence_import_id=made.id, position=1, source_id="after"
        )
        assert migrated_case.objects.get(id=new.id).parts is None
    finally:
        executor.loader.build_graph()
        executor.migrate(original_targets, state=detach_apps(state))
