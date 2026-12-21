"""Per-scenario batch provenance and ``group_by=batch`` support."""

import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    HarnessScenarioBatch,
    HarnessSuiteVersion,
    HostedHarnessScenario,
    ScenarioSource,
)
from simulate.models.harness_scenario_batches import UNBATCHED_GROUP_KEY
from simulate.models.harness_versioning import VersionOrigin, VersionStatus
from simulate.selectors import harness_scenario_batches as batch_selectors
from simulate.services import harness_scenario_batches as batch_services
from simulate.services.harness_scenarios import index_scenarios, pair_scenarios
from simulate.services.harness_versioning.versions import add_members
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_scenario_amend import SUITE, _job

pytestmark = pytest.mark.django_db


@pytest.fixture
def environment(user, workspace):
    job = _job(user, workspace, SUITE)
    index_scenarios(job, SUITE)
    return job


def _keys(environment):
    return list(
        HostedHarnessScenario.no_workspace_objects.filter(job=environment)
        .order_by("number")
        .values_list("scenario_key", flat=True)
    )


def _client(user, environment):
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(HTTP_X_WORKSPACE_ID=str(environment.workspace_id))
    return client


def _suite_version(environment, version_number, user=None):
    return HarnessSuiteVersion.no_workspace_objects.create(
        job=environment,
        organization=environment.organization,
        workspace=environment.workspace,
        version_number=version_number,
        status=VersionStatus.ACTIVE,
        origin=VersionOrigin.MANUAL,
        hash=f"sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}",
        archive_object_key=f"suites/{version_number}.tar.gz",
        archive_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        archive_size=128,
        scenario_count=1,
        created_by=user,
    )


class TestScenarioBatchServiceAndSelectors:
    def test_create_batch_attaches_scenarios_and_reads_provenance(
        self, user, environment
    ):
        first, second = _keys(environment)
        suite_version = _suite_version(environment, 4, user=user)

        batch = batch_services.create_scenario_batch(
            environment=environment,
            source=ScenarioSource.MANUAL,
            label="Arjun added refund edge cases",
            suite_version=suite_version,
            created_by=user,
            scenario_keys=[first],
        )

        provenance = batch_selectors.batches_by_scenario(
            environment=environment,
            scenario_keys=[first, second],
        )
        assert provenance[first]["provenance_source"] == ScenarioSource.MANUAL
        assert provenance[first]["added_by"] == {
            "id": str(user.id),
            "name": user.name,
        }
        assert provenance[first]["added_at"] is not None
        assert provenance[first]["batch"] == {
            "id": str(batch.id),
            "label": "Arjun added refund edge cases",
            "source": ScenarioSource.MANUAL,
            "version_label": "v4",
            "added_by": {"id": str(user.id), "name": user.name},
            "added_at": batch.created_at.isoformat(),
        }

        # Historical/unbatched scenario stays null rather than fabricated.
        assert provenance[second]["batch"] is None
        assert provenance[second]["provenance_source"] is None
        assert provenance[second]["added_by"] is None
        assert provenance[second]["added_at"] is None

    def test_add_members_creates_batches_and_preserves_existing_and_resets_deleted(
        self, user, environment
    ):
        first, second = _keys(environment)
        rows_by_key = {
            row.scenario_key: row
            for row in HostedHarnessScenario.no_workspace_objects.filter(
                job=environment
            )
        }
        evidence_import = EvidenceImport.objects.create(
            organization=environment.organization,
            workspace=environment.workspace,
            environment=environment,
            source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
            suite="Imported refund calls",
            created_by=user,
        )
        EvidenceImportCase.objects.create(
            evidence_import=evidence_import,
            position=0,
            source_id="tr-batch-1",
            scenario_key=first,
            status=EvidenceImportCase.Status.ADDED,
        )

        v1 = _suite_version(environment, 1, user=user)
        v1.origin = VersionOrigin.AUTHORING
        v1.summary = "Initial build"
        v1.save(update_fields=["origin", "summary"])

        add_members(
            v1,
            [
                (rows_by_key[first], {"name": "one", "tests": "first"}),
                (rows_by_key[second], {"name": "two", "tests": "second"}),
            ],
        )

        row_one = HostedHarnessScenario.no_workspace_objects.get(
            job=environment, scenario_key=first
        )
        row_two = HostedHarnessScenario.no_workspace_objects.get(
            job=environment, scenario_key=second
        )
        assert row_one.batch is not None
        assert row_one.batch.evidence_import_id == evidence_import.id
        assert row_one.provenance_source == ScenarioSource.TRANSCRIPT
        assert row_two.batch is not None
        assert row_two.batch.suite_version_id == v1.id
        assert row_two.provenance_source == ScenarioSource.DERIVED

        # Simulate a legacy pre-deploy row (present in v1 with batch=None) + a newly introduced row in v2.
        HostedHarnessScenario.no_workspace_objects.filter(id=row_one.id).update(
            batch=None, added_by=None, added_at=None, provenance_source=""
        )
        row_one.refresh_from_db()
        row_three = HostedHarnessScenario.no_workspace_objects.create(
            job=environment,
            scenario_key="three-new-key",
            number=3,
            name="three",
            tests="third",
        )
        older_import = EvidenceImport.objects.create(
            organization=environment.organization,
            workspace=environment.workspace,
            environment=environment,
            source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
            suite="Older import",
            created_by=user,
        )
        EvidenceImportCase.objects.create(
            evidence_import=older_import,
            position=0,
            source_id="sess-old",
            scenario_key=row_three.scenario_key,
            status=EvidenceImportCase.Status.ADDED,
        )
        newer_import = EvidenceImport.objects.create(
            organization=environment.organization,
            workspace=environment.workspace,
            environment=environment,
            source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
            suite="Newer call import",
            created_by=user,
        )
        EvidenceImportCase.objects.create(
            evidence_import=newer_import,
            position=0,
            source_id="call-new",
            scenario_key=row_three.scenario_key,
            status=EvidenceImportCase.Status.ADDED,
        )

        # v2 has parent=v1: drops row_two, keeps legacy row_one, adds row_three.
        v2 = _suite_version(environment, 2, user=user)
        v2.parent = v1
        v2.origin = VersionOrigin.CHAT
        v2.save(update_fields=["parent", "origin"])
        add_members(
            v2,
            [
                (row_one, {"name": "one", "tests": "edited"}),
                (row_three, {"name": "three", "tests": "third"}),
            ],
        )
        row_one.refresh_from_db()
        row_three.refresh_from_db()
        # (a) Legacy row already in parent suite stays batch=None (not mis-stamped).
        assert row_one.batch_id is None
        assert row_one.provenance_source == ""
        # (b) Newly introduced key gets stamped with latest EvidenceImport batch.
        assert row_three.batch is not None
        assert row_three.batch.evidence_import_id == newer_import.id
        assert row_three.provenance_source == ScenarioSource.TRANSCRIPT

        # (c) Re-adding pruned row_two in v3 (parent=v2, where row_two was absent) stamps a new batch.
        original_batch_id = row_two.batch_id
        v3 = _suite_version(environment, 3, user=user)
        v3.parent = v2
        v3.origin = VersionOrigin.MANUAL
        v3.summary = "Re-added two"
        v3.save(update_fields=["parent", "origin", "summary"])
        add_members(
            v3,
            [
                (row_one, {"name": "one", "tests": "edited"}),
                (row_two, {"name": "two", "tests": "reborn"}),
                (row_three, {"name": "three", "tests": "third"}),
            ],
        )
        row_two.refresh_from_db()
        assert row_two.batch_id is not None
        assert row_two.batch_id != original_batch_id
        assert row_two.batch.suite_version_id == v3.id
        assert row_two.provenance_source == ScenarioSource.MANUAL

        # Resurrecting a deleted row via pair_scenarios without a new version preserves its batch.
        reborn_batch_id = row_two.batch_id
        HostedHarnessScenario.no_workspace_objects.filter(id=row_two.id).update(
            deleted=True, deleted_at=timezone.now()
        )
        repaired = pair_scenarios(
            environment,
            [{"name": "two", "tests": "reborn"}],
            prune=False,
        )
        assert repaired[0][0].batch_id == reborn_batch_id

    def test_invalid_source_or_overlong_label_is_refused(self, user, environment):
        with pytest.raises(HostedHarnessError) as bad_source:
            batch_services.create_scenario_batch(
                environment=environment,
                source="made_up_source",
                created_by=user,
            )
        assert bad_source.value.status_code == 400
        assert bad_source.value.code == "scenario_batch_invalid"

        with pytest.raises(HostedHarnessError) as bad_label:
            batch_services.create_scenario_batch(
                environment=environment,
                source=ScenarioSource.MANUAL,
                label="x" * (batch_services.MAX_BATCH_LABEL_LENGTH + 1),
                created_by=user,
            )
        assert bad_label.value.status_code == 400

    def test_source_mapping_helpers(self):
        assert (
            batch_services.source_from_version_origin(VersionOrigin.AUTHORING)
            == ScenarioSource.DERIVED
        )
        assert (
            batch_services.source_from_version_origin(VersionOrigin.CHAT)
            == ScenarioSource.CHAT
        )
        assert batch_services.source_from_version_origin("unknown") is None
        assert (
            batch_services.source_from_evidence_kind(EvidenceImport.SourceKind.DATASET)
            == ScenarioSource.DATASET
        )
        assert batch_services.source_from_evidence_kind(None) is None

    def test_batch_read_and_attach_are_single_query_operations(self, user, workspace):
        many = [
            {"name": f"case-{index}", "tests": f"check {index}"} for index in range(20)
        ]
        environment = _job(user, workspace, many)
        index_scenarios(environment, many)
        keys = _keys(environment)
        batch = batch_services.create_scenario_batch(
            environment=environment,
            source=ScenarioSource.EXTEND,
            label="Extended batch",
            created_by=user,
        )

        with CaptureQueriesContext(connection) as update_queries:
            updated = batch_services.attach_scenarios_to_batch(
                batch=batch,
                scenario_keys=keys,
            )
        assert updated == len(keys)
        assert len(update_queries.captured_queries) == 1

        with CaptureQueriesContext(connection) as read_queries:
            by_key = batch_selectors.batches_by_scenario(
                environment=environment,
                scenario_keys=keys,
            )
        assert len(by_key) == len(keys)
        assert len(read_queries.captured_queries) == 1


class TestScenarioListBatchIntegration:
    def test_scenario_list_exposes_batch_provenance_and_supports_group_by_batch(
        self, user, environment
    ):
        first, second = _keys(environment)
        suite_version = _suite_version(environment, 2, user=user)
        batch = batch_services.create_scenario_batch(
            environment=environment,
            source=ScenarioSource.CHAT,
            label="Chat batch",
            suite_version=suite_version,
            created_by=user,
            scenario_keys=[first],
        )

        client = _client(user, environment)
        response = client.get(
            f"/simulate/api/harness-jobs/{environment.id}/scenarios/",
            {"group_by": "batch"},
        )
        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["group_by"] == "batch"
        assert any(grouping["value"] == "batch" for grouping in payload["groupings"])

        rows_by_key = {row["scenario_key"]: row for row in payload["results"]}
        assert rows_by_key[first]["batch"] == {
            "id": str(batch.id),
            "label": "Chat batch",
            "source": ScenarioSource.CHAT,
            "version_label": "v2",
            "added_by": {"id": str(user.id), "name": user.name},
            "added_at": rows_by_key[first]["batch"]["added_at"],
        }
        assert rows_by_key[first]["provenance_source"] == ScenarioSource.CHAT
        assert rows_by_key[first]["added_by"] == {
            "id": str(user.id),
            "name": user.name,
        }
        assert rows_by_key[first]["group"] == "Chat batch"

        assert rows_by_key[second]["batch"] is None
        assert rows_by_key[second]["group"] == batch_selectors.UNBATCHED_GROUP_LABEL

        groups_by_name = {group["name"]: group for group in payload["groups"]}
        assert groups_by_name["Chat batch"] == {
            "key": str(batch.id),
            "name": "Chat batch",
            "count": 1,
            "total": 1,
        }
        assert groups_by_name[batch_selectors.UNBATCHED_GROUP_LABEL] == {
            "key": UNBATCHED_GROUP_KEY,
            "name": batch_selectors.UNBATCHED_GROUP_LABEL,
            "count": 1,
            "total": 1,
        }

    def test_group_by_batch_keeps_separate_unlabeled_batches_distinct_and_newest_first(
        self, user, workspace
    ):
        three = [
            {"name": "alpha", "tests": "first"},
            {"name": "beta", "tests": "second"},
            {"name": "gamma", "tests": "third"},
        ]
        environment = _job(user, workspace, three)
        index_scenarios(environment, three)
        first, second, third = _keys(environment)

        older_time = timezone.now() - timedelta(hours=3)
        newer_time = timezone.now() - timedelta(minutes=10)
        older_batch = batch_services.create_scenario_batch(
            environment=environment,
            source=ScenarioSource.MANUAL,
            label="",
            created_by=user,
            scenario_keys=[first],
        )
        newer_batch = batch_services.create_scenario_batch(
            environment=environment,
            source=ScenarioSource.MANUAL,
            label="",
            created_by=user,
            scenario_keys=[second],
        )
        HarnessScenarioBatch.no_workspace_objects.filter(id=older_batch.id).update(
            created_at=older_time
        )
        HarnessScenarioBatch.no_workspace_objects.filter(id=newer_batch.id).update(
            created_at=newer_time
        )

        client = _client(user, environment)
        response = client.get(
            f"/simulate/api/harness-jobs/{environment.id}/scenarios/",
            {"group_by": "batch"},
        )
        assert response.status_code == 200, response.content
        payload = response.json()
        # Newest batch first, older batch second, unbatched last — never merged despite identical label.
        assert [row["scenario_key"] for row in payload["results"]] == [
            second,
            first,
            third,
        ]
        assert payload["groups"] == [
            {"key": str(newer_batch.id), "name": "By hand", "count": 1, "total": 1},
            {"key": str(older_batch.id), "name": "By hand", "count": 1, "total": 1},
            {"key": UNBATCHED_GROUP_KEY, "name": "Unbatched", "count": 1, "total": 1},
        ]

        # Paginated group_by=batch puts the newest batch on page 1 before older batches.
        paged = client.get(
            f"/simulate/api/harness-jobs/{environment.id}/scenarios/",
            {"group_by": "batch", "limit": 1, "page": 1},
        )
        assert paged.status_code == 200, paged.content
        assert [row["scenario_key"] for row in paged.json()["results"]] == [second]
        assert paged.json()["groups"] == [
            {"key": str(newer_batch.id), "name": "By hand", "count": 1, "total": 1}
        ]
