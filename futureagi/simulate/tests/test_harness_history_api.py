"""Unified environment scenarios history timeline over existing versions, runs and imports."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from simulate.models import EvidenceImport, EvidenceImportCase
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_scenario_archive_api import _save
from simulate.tests.test_harness_scenario_runs import _complete_run
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_drafts import _amend
from simulate.tests.test_harness_versioning_drafts import (  # noqa: F401 - fixture
    versioning_on as versioning_on,
)
from simulate.tests.test_harness_versioning_rollback import _built

pytestmark = pytest.mark.django_db
ENVS_BASE = "/simulate/api/harness-environments"


def test_history_merges_versions_runs_and_imports_newest_first(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "hist-merge")
    first = _key(NAMES[0])
    base = timezone.now() - timedelta(hours=1)

    _amend(auth_client, environment, NAMES[0], "tests", "updated wording")
    _save(environment, user, key="hist-save")
    environment.refresh_from_db()

    run = _complete_run(
        environment,
        {first: ["passed"]},
        key="hist-run",
        completed_at=base + timedelta(minutes=30),
    )

    evidence = EvidenceImport.objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
        goal=EvidenceImport.Goal.REPRODUCE,
        suite="Refunds",
        created_by=user,
    )
    EvidenceImportCase.objects.create(
        evidence_import=evidence,
        position=0,
        source_id="tr-1",
    )

    response = auth_client.get(f"{ENVS_BASE}/{environment.id}/scenarios/history/")
    assert response.status_code == 200, response.content
    body = response.json()
    kinds = {item["kind"] for item in body["results"]}
    assert {"suite_version", "environment_version", "run", "evidence_import"} <= kinds

    timestamps = [item["occurred_at"] for item in body["results"]]
    assert timestamps == sorted(timestamps, reverse=True)

    run_entry = next(item for item in body["results"] if item["kind"] == "run")
    assert run_entry["test_execution_id"] == str(run.test_execution_id)
    assert run_entry["run_id"] == str(run.id)
    assert run_entry["run_number"] == 1
    assert run_entry["outcome_status"] == "passed"

    import_entry = next(
        item for item in body["results"] if item["kind"] == "evidence_import"
    )
    assert import_entry["scenario_count"] == 1
    assert import_entry["origin"] == "transcript"
    assert import_entry["actor"]["id"] == str(user.id)


def test_history_supports_cursor_pagination_and_kind_filter(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "hist-page")
    first = _key(NAMES[0])
    base = timezone.now() - timedelta(hours=2)
    for idx in range(3):
        _complete_run(
            environment,
            {first: ["passed"]},
            key=f"hp-{idx}",
            completed_at=base + timedelta(minutes=idx * 10),
        )

    page1 = auth_client.get(
        f"{ENVS_BASE}/{environment.id}/scenarios/history/",
        {"kind": "run", "limit": 2},
    )
    assert page1.status_code == 200, page1.content
    body1 = page1.json()
    assert len(body1["results"]) == 2
    assert all(item["kind"] == "run" for item in body1["results"])
    assert body1["has_more"] is True
    assert body1["next_before"] is not None

    page2 = auth_client.get(
        f"{ENVS_BASE}/{environment.id}/scenarios/history/",
        {"kind": "run", "limit": 2, "before": body1["next_before"]},
    )
    assert page2.status_code == 200, page2.content
    body2 = page2.json()
    assert len(body2["results"]) == 1
    assert body2["has_more"] is False
    seen_ids = {item["id"] for item in body1["results"]} | {
        item["id"] for item in body2["results"]
    }
    assert len(seen_ids) == 3


def test_history_works_when_versioning_is_disabled_and_validates_query(
    user, workspace, storage, auth_client, settings
):
    environment = _built(user, workspace, "hist-noversion")
    first = _key(NAMES[0])
    _complete_run(environment, {first: ["passed"]}, key="hnv-1")

    settings.HARNESS_VERSIONING_ENABLED = False
    ok = auth_client.get(f"{ENVS_BASE}/{environment.id}/scenarios/history/")
    assert ok.status_code == 200, ok.content
    kinds = {item["kind"] for item in ok.json()["results"]}
    assert "run" in kinds
    assert "suite_version" not in kinds
    assert "environment_version" not in kinds

    bad_limit = auth_client.get(
        f"{ENVS_BASE}/{environment.id}/scenarios/history/", {"limit": 500}
    )
    assert bad_limit.status_code == 400

    bad_kind = auth_client.get(
        f"{ENVS_BASE}/{environment.id}/scenarios/history/", {"kind": "bogus"}
    )
    assert bad_kind.status_code == 400


def test_history_compound_cursor_preserves_same_timestamp_entries_and_excludes_deleted_cases(
    user, workspace, storage
):
    from uuid import UUID

    from simulate.selectors.harness_history import HistoryKind, environment_history

    environment = _built(user, workspace, "hist-cursor-eq")
    first = _key(NAMES[0])
    same_ts = timezone.now() - timedelta(minutes=30)
    run_a = _complete_run(
        environment, {first: ["passed"]}, key="eq-a", completed_at=same_ts
    )
    run_b = _complete_run(
        environment, {first: ["failed"]}, key="eq-b", completed_at=same_ts
    )

    page1 = environment_history(environment, kinds=[HistoryKind.RUN], limit=1)
    assert len(page1["results"]) == 1
    assert page1["has_more"] is True
    assert page1["next_before"] is not None
    assert page1["next_before_id"] == page1["results"][0]["id"]

    page2 = environment_history(
        environment,
        kinds=[HistoryKind.RUN],
        limit=1,
        before=same_ts,
        before_id=UUID(page1["next_before_id"]),
    )
    assert len(page2["results"]) == 1
    assert page2["has_more"] is False
    assert {page1["results"][0]["id"], page2["results"][0]["id"]} == {
        str(run_a.id),
        str(run_b.id),
    }

    evidence = EvidenceImport.objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
        created_by=user,
    )
    EvidenceImportCase.objects.create(
        evidence_import=evidence, position=0, source_id="live-case"
    )
    EvidenceImportCase.objects.create(
        evidence_import=evidence, position=1, source_id="deleted-case", deleted=True
    )
    imports = environment_history(environment, kinds=[HistoryKind.EVIDENCE_IMPORT])
    assert imports["results"][0]["scenario_count"] == 1


def test_history_orders_activated_suite_version_by_activation_time_not_draft_created_at(
    user, workspace, storage, auth_client
):
    from simulate.models.harness_versioning import HarnessSuiteVersion, VersionStatus
    from simulate.models.hosted_harness import HostedHarnessJob

    environment = _built(user, workspace, "hist-activation-ts")
    first = _key(NAMES[0])
    t_initial = timezone.now() - timedelta(hours=3)
    t_draft_opened = timezone.now() - timedelta(hours=2)
    t_run_ran = timezone.now() - timedelta(hours=1)

    HarnessSuiteVersion.no_workspace_objects.filter(job=environment).update(
        created_at=t_initial, updated_at=t_initial
    )

    # Open a draft at 10:00 (2h ago).
    _amend(auth_client, environment, NAMES[0], "tests", "draft opened earlier")
    draft = HarnessSuiteVersion.no_workspace_objects.get(
        job=environment, status=VersionStatus.DRAFT
    )
    HarnessSuiteVersion.no_workspace_objects.filter(id=draft.id).update(
        created_at=t_draft_opened, updated_at=t_draft_opened
    )

    # Run executes at 10:30 (1h ago).
    run = _complete_run(
        environment,
        {first: ["passed"]},
        key="hist-act-run",
        completed_at=t_run_ran,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(created_at=t_run_ran)

    # Activate/save the draft now (11:00 — strictly after the 10:30 run).
    _save(environment, user, key="hist-act-save")
    environment.refresh_from_db()
    activated = HarnessSuiteVersion.no_workspace_objects.get(
        id=environment.suite_version_id
    )
    assert activated.created_at == t_draft_opened
    assert activated.updated_at > t_run_ran

    response = auth_client.get(
        f"{ENVS_BASE}/{environment.id}/scenarios/history/",
        {"kind": ["suite_version", "run"]},
    )
    assert response.status_code == 200, response.content
    items = response.json()["results"]
    activated_index = next(
        idx for idx, item in enumerate(items) if item["id"] == str(activated.id)
    )
    run_index = next(idx for idx, item in enumerate(items) if item["id"] == str(run.id))
    assert activated_index < run_index
    assert items[activated_index]["occurred_at"] == activated.updated_at.isoformat()
