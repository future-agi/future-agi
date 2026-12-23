"""Tests for dedicated MCP key streamable /mcp accounting and dataset/transcript
held-back lineage tracking."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import httpx
import pytest
from asgiref.sync import sync_to_async
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from mcp_server import mcp_app
from model_hub.models.develop_dataset import Dataset, Row
from simulate.held_back_metadata import FULL_SCOPE_READ_AT
from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    HarnessSuiteMember,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.services.harness_verify import _unread_selection, mark_full_scope_read
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_full_scope_reads import (
    _other_org_job,
    _other_workspace,
    _seeded,
    _stamp,
)
from simulate.tests.test_harness_verify import _api_key, _hold
from simulate.tests.test_harness_verify import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_harness_verify import storage as storage
from simulate.tests.test_harness_verify import temporal as temporal
from simulate.tests.test_harness_verify import versioning_on as versioning_on

pytestmark = pytest.mark.django_db


def _register_late_case(
    environment: HostedHarnessJob,
    *,
    source_kind: str,
    dataset: Dataset | None,
    source_id: str,
    content_digest: str,
    stamp: datetime,
) -> tuple[str, EvidenceImportCase]:
    """Create an added import case and suite member dated one hour past ``stamp``."""
    scenario_key = f"late-{uuid.uuid4().hex[:10]}"
    late = stamp + timedelta(hours=1)
    imp = EvidenceImport.objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        project=None,
        dataset=dataset,
        source_kind=source_kind,
    )
    case = EvidenceImportCase.objects.create(
        evidence_import=imp,
        position=0,
        source_id=source_id,
        digest="d" * 64,
        content_digest=content_digest,
        status=EvidenceImportCase.Status.ADDED,
        scenario_key=scenario_key,
        parts={},
    )
    EvidenceImportCase._base_manager.filter(pk=case.pk).update(created_at=late)
    scenario = HostedHarnessScenario.no_workspace_objects.create(
        job=environment,
        scenario_key=scenario_key,
    )
    HostedHarnessScenario.no_workspace_objects.filter(pk=scenario.pk).update(
        created_at=late
    )
    next_number = (
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).count()
        + 10
    )
    HarnessSuiteMember.no_workspace_objects.create(
        suite_version_id=environment.suite_version_id,
        scenario=scenario,
        scenario_key=scenario_key,
        number=next_number,
        content={"folder": f"scenarios/{scenario_key}"},
    )
    return scenario_key, case


def _create_origin_case(
    environment: HostedHarnessJob,
    *,
    source_kind: str,
    dataset: Dataset | None,
    source_id: str,
    content_digest: str,
    status: str,
    stamp: datetime,
    import_deleted: bool = False,
) -> EvidenceImportCase:
    """Create an earlier import case dated one hour before ``stamp``."""
    earlier = EvidenceImport.objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        project=None,
        dataset=dataset,
        source_kind=source_kind,
    )
    case = EvidenceImportCase.objects.create(
        evidence_import=earlier,
        position=0,
        source_id=source_id,
        digest="e" * 64,
        content_digest=content_digest,
        status=status,
        scenario_key=f"origin-{uuid.uuid4().hex[:10]}",
        parts={},
    )
    EvidenceImportCase._base_manager.filter(pk=case.pk).update(
        created_at=stamp - timedelta(hours=1)
    )
    if import_deleted:
        EvidenceImport._base_manager.filter(pk=earlier.pk).update(deleted=True)
    return case


def _stamp_and_read(environment: HostedHarnessJob) -> datetime:
    mark_full_scope_read(environment.organization_id)
    environment.refresh_from_db()
    return datetime.fromisoformat(environment.payload["metadata"][FULL_SCOPE_READ_AT])


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_dedicated_mcp_key_over_streamable_mcp_marks_org_environments(
    user, workspace, monkeypatch
):
    sibling = await sync_to_async(_other_workspace)(user)
    jobs = [
        await sync_to_async(_seeded)(workspace),
        await sync_to_async(_seeded)(sibling),
    ]
    unrelated = await sync_to_async(_other_org_job)(user)
    key = await sync_to_async(_api_key)(user, workspace, "mcp")

    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    mcp_app.get_mcp_streamable_app()

    async with (
        mcp_app._session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
            base_url="http://localhost",
            headers={
                "X-Api-Key": key.api_key,
                "X-Secret-Key": key.secret_key,
            },
        ) as http_client,
        streamable_http_client(
            "http://localhost/mcp", http_client=http_client
        ) as streams,
    ):
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            result = await session.call_tool("list_datasets", {})

    assert result.isError is False
    for job in jobs:
        assert await sync_to_async(_stamp)(job) is not None
    assert await sync_to_async(_stamp)(unrelated) is None


class TestDatasetSourceLineage:
    @pytest.mark.parametrize("link", ["dataset_row", "digest"])
    @pytest.mark.parametrize(
        "origin_status, origin_import_deleted",
        [
            (EvidenceImportCase.Status.DISCARDED, False),
            (EvidenceImportCase.Status.DISCARDED, True),
            (EvidenceImportCase.Status.DUPLICATE, False),
            (EvidenceImportCase.Status.ADDED, False),
        ],
    )
    def test_late_dataset_reimport_matching_row_or_digest_is_excluded(
        self,
        environment,
        user,
        link,
        origin_status,
        origin_import_deleted,
    ):
        dataset = Dataset.objects.create(
            name=f"Lineage dataset {uuid.uuid4().hex[:6]}",
            organization=environment.organization,
            workspace=environment.workspace,
            user=user,
        )
        stamp = _stamp_and_read(environment)
        post_stamp_row = Row.no_workspace_objects.create(dataset=dataset, order=0)
        Row._base_manager.filter(pk=post_stamp_row.pk).update(
            created_at=stamp + timedelta(hours=1)
        )
        shared_row_id = str(post_stamp_row.id)
        shared_digest = "a" * 64
        scenario_key, _ = _register_late_case(
            environment,
            source_kind=EvidenceImport.SourceKind.DATASET,
            dataset=dataset,
            source_id=shared_row_id,
            content_digest=shared_digest if link == "digest" else "",
            stamp=stamp,
        )
        _create_origin_case(
            environment,
            source_kind=EvidenceImport.SourceKind.DATASET,
            dataset=dataset,
            source_id=shared_row_id if link == "dataset_row" else str(uuid.uuid4()),
            content_digest=shared_digest if link == "digest" else "",
            status=origin_status,
            stamp=stamp,
            import_deleted=origin_import_deleted,
        )
        _hold(environment, [scenario_key])
        with pytest.raises(HostedHarnessError, match="session with full access"):
            _unread_selection(environment)

    def test_late_dataset_case_from_other_dataset_with_same_row_id_stays_unread(
        self, environment, user
    ):
        dataset_a = Dataset.objects.create(
            name=f"Dataset A {uuid.uuid4().hex[:6]}",
            organization=environment.organization,
            workspace=environment.workspace,
            user=user,
        )
        dataset_b = Dataset.objects.create(
            name=f"Dataset B {uuid.uuid4().hex[:6]}",
            organization=environment.organization,
            workspace=environment.workspace,
            user=user,
        )
        stamp = _stamp_and_read(environment)
        post_stamp_row = Row.no_workspace_objects.create(dataset=dataset_b, order=0)
        Row._base_manager.filter(pk=post_stamp_row.pk).update(
            created_at=stamp + timedelta(hours=1)
        )
        shared_row_id = str(post_stamp_row.id)
        scenario_key, _ = _register_late_case(
            environment,
            source_kind=EvidenceImport.SourceKind.DATASET,
            dataset=dataset_b,
            source_id=shared_row_id,
            content_digest="",
            stamp=stamp,
        )
        _create_origin_case(
            environment,
            source_kind=EvidenceImport.SourceKind.DATASET,
            dataset=dataset_a,
            source_id=shared_row_id,
            content_digest="",
            status=EvidenceImportCase.Status.DISCARDED,
            stamp=stamp,
        )
        _hold(environment, [scenario_key])
        assert _unread_selection(environment)[1] == [scenario_key]


class TestTranscriptSourceLineage:
    @pytest.mark.parametrize(
        "origin_status, origin_import_deleted",
        [
            (EvidenceImportCase.Status.DISCARDED, False),
            (EvidenceImportCase.Status.DISCARDED, True),
            (EvidenceImportCase.Status.DUPLICATE, False),
            (EvidenceImportCase.Status.ADDED, False),
        ],
    )
    def test_late_transcript_reimport_matching_content_digest_is_excluded(
        self,
        environment,
        origin_status,
        origin_import_deleted,
    ):
        stamp = _stamp_and_read(environment)
        shared_digest = "b" * 64
        scenario_key, _ = _register_late_case(
            environment,
            source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
            dataset=None,
            source_id=str(uuid.uuid4()),
            content_digest=shared_digest,
            stamp=stamp,
        )
        _create_origin_case(
            environment,
            source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
            dataset=None,
            source_id=str(uuid.uuid4()),
            content_digest=shared_digest,
            status=origin_status,
            stamp=stamp,
            import_deleted=origin_import_deleted,
        )
        _hold(environment, [scenario_key])
        with pytest.raises(HostedHarnessError, match="session with full access"):
            _unread_selection(environment)

    @pytest.mark.parametrize(
        "late_digest, origin_digest",
        [
            ("", ""),
            ("1" * 64, "2" * 64),
        ],
    )
    def test_late_transcript_same_source_id_without_matching_digest_stays_unread(
        self, environment, late_digest, origin_digest
    ):
        stamp = _stamp_and_read(environment)
        shared_source_id = str(uuid.uuid4())
        scenario_key, _ = _register_late_case(
            environment,
            source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
            dataset=None,
            source_id=shared_source_id,
            content_digest=late_digest,
            stamp=stamp,
        )
        _create_origin_case(
            environment,
            source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
            dataset=None,
            source_id=shared_source_id,
            content_digest=origin_digest,
            status=EvidenceImportCase.Status.DISCARDED,
            stamp=stamp,
        )
        _hold(environment, [scenario_key])
        assert _unread_selection(environment)[1] == [scenario_key]
