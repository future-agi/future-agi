"""Tests for retired_keys handling of private evidence-check scenario rows."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from simulate.models import (
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.harness_versioning import HashKind, VersionOrigin, VersionStatus
from simulate.services.harness_versioning.versions import retired_keys


def _make_job_and_suite(origin: str):
    org = Organization.objects.create(name=f"org-{uuid.uuid4().hex[:6]}")
    user = User.objects.create_user(
        email=f"u-{uuid.uuid4().hex[:6]}@example.test",
        password="test-password",
        organization=org,
    )
    ws = Workspace.objects.create(
        name="default",
        organization=org,
        is_default=True,
        created_by=user,
    )
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        run_id=uuid.uuid4(),
        idempotency_key=f"idem-{uuid.uuid4().hex[:8]}",
        request_digest="sha256:" + "0" * 64,
        schema_version="futureagi.harness-job.v1",
        payload={},
        state=HostedHarnessJob.State.COMPLETED,
        seed=42,
        scenario_count=1,
        artifact_level="full",
        max_artifact_bytes=1024,
        deadline_at=datetime.now(UTC) + timedelta(hours=1),
    )
    suite = HarnessSuiteVersion.no_workspace_objects.create(
        job=job,
        organization=org,
        workspace=ws,
        status=VersionStatus.ACTIVE,
        origin=origin,
        hash="sha256:" + uuid.uuid4().hex * 2,
        hash_kind=HashKind.TREE_V1,
        archive_object_key=f"test/suites/{uuid.uuid4().hex}.tar.gz",
        archive_sha256="0" * 64,
        archive_size=128,
        created_by=user,
        scenario_count=1,
    )
    return job, suite, user


@pytest.mark.django_db
def test_retired_keys_ignores_private_evidence_check_only_rows():
    job, check_suite, _user = _make_job_and_suite(VersionOrigin.EVIDENCE_CHECK)
    scenario = HostedHarnessScenario.no_workspace_objects.create(
        job=job,
        scenario_key="evidence-03d999c164a3",
        number=1,
        deleted=True,
    )
    HarnessSuiteMember.no_workspace_objects.create(
        suite_version=check_suite,
        scenario=scenario,
        scenario_key=scenario.scenario_key,
        number=1,
        content={"scenario_key": scenario.scenario_key},
    )

    assert retired_keys(job, [{"scenario_key": "evidence-03d999c164a3"}]) == []


@pytest.mark.django_db
def test_retired_keys_still_blocks_previously_published_deleted_row():
    job, check_suite, user = _make_job_and_suite(VersionOrigin.EVIDENCE_CHECK)
    published_suite = HarnessSuiteVersion.no_workspace_objects.create(
        job=job,
        organization=job.organization,
        workspace=job.workspace,
        status=VersionStatus.ACTIVE,
        origin=VersionOrigin.MANUAL,
        hash="sha256:" + uuid.uuid4().hex * 2,
        hash_kind=HashKind.TREE_V1,
        archive_object_key=f"test/suites/{uuid.uuid4().hex}.tar.gz",
        archive_sha256="0" * 64,
        archive_size=128,
        created_by=user,
        scenario_count=1,
    )
    scenario = HostedHarnessScenario.no_workspace_objects.create(
        job=job,
        scenario_key="evidence-0bc04c3e0c93",
        number=1,
        deleted=True,
    )
    for sv in (check_suite, published_suite):
        HarnessSuiteMember.no_workspace_objects.create(
            suite_version=sv,
            scenario=scenario,
            scenario_key=scenario.scenario_key,
            number=1,
            content={"scenario_key": scenario.scenario_key},
        )

    assert retired_keys(job, [{"scenario_key": "evidence-0bc04c3e0c93"}]) == [
        "evidence-0bc04c3e0c93"
    ]


@pytest.mark.django_db
def test_retired_keys_still_blocks_deleted_row_without_suite_members():
    job, _suite, _user = _make_job_and_suite(VersionOrigin.MANUAL)
    HostedHarnessScenario.no_workspace_objects.create(
        job=job,
        scenario_key="removed-scenario",
        number=1,
        deleted=True,
    )

    assert retired_keys(job, [{"scenario_key": "removed-scenario"}]) == [
        "removed-scenario"
    ]
