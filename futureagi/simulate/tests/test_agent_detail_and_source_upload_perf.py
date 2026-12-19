"""Regression tests for agent detail read caching/query bounds and source archive upload."""

from __future__ import annotations

import io
import tarfile
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from model_hub.models.ai_model import AIModel
from simulate.models import AgentDefinition, HostedHarnessJob, RunTest
from simulate.services.agent_overview import (
    _HAS_TRACES_CACHE_KEY,
    observe_project_detail,
    version_list_context,
)
from simulate.services.hosted_harness_gateway import store_source_archive
from tracer.models.project import Project


@pytest.mark.unit
def test_store_source_archive_uses_fast_gzip_and_preserves_tar_contents():
    org = SimpleNamespace(id=uuid.uuid4())
    files = [
        SimpleUploadedFile("agent.py", b"print('hello')\n"),
        SimpleUploadedFile("README.md", b"# Agent\n"),
    ]
    paths = ["agent.py", "README.md"]

    captured_kwargs: dict[str, object] = {}
    real_tar_open = tarfile.open

    def spy_tar_open(*args, **kwargs):
        captured_kwargs.update(kwargs)
        return real_tar_open(*args, **kwargs)

    stored_objects: list[bytes] = []
    fake_client = MagicMock()
    fake_client.put_object.side_effect = lambda **kw: stored_objects.append(
        kw["data"].read()
    )

    with (
        patch("simulate.services.hosted_harness_gateway.tarfile.open", spy_tar_open),
        patch(
            "simulate.services.hosted_harness_gateway.get_storage_client",
            return_value=fake_client,
        ),
        patch("simulate.services.hosted_harness_gateway.ensure_bucket"),
    ):
        result = store_source_archive(org, files, paths, "my-agent")

    assert captured_kwargs.get("compresslevel") == 1
    assert result["file_count"] == 2
    assert result["source_fingerprint"]
    assert len(stored_objects) == 1
    with tarfile.open(fileobj=io.BytesIO(stored_objects[0]), mode="r:gz") as tar:
        assert sorted(tar.getnames()) == ["source/README.md", "source/agent.py"]


@pytest.mark.django_db
def test_observe_project_detail_caches_bool_has_traces_and_skips_none(
    organization, workspace
):
    project = Project.no_workspace_objects.create(
        name="Cached Observe Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        source="prototype",
    )
    agent = AgentDefinition.objects.create(
        agent_name="Observed Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        languages=["en"],
        organization=organization,
        workspace=workspace,
        production_project=project,
    )
    cache_key = _HAS_TRACES_CACHE_KEY.format(project_id=project.id)
    cache.delete(cache_key)

    try:
        with patch(
            "simulate.services.agent_overview.project_has_traces", return_value=True
        ) as check:
            first = observe_project_detail(agent)
            second = observe_project_detail(agent)
            assert first == {
                "id": str(project.id),
                "name": "Cached Observe Project",
                "has_traces": True,
            }
            assert second == first
            check.assert_called_once_with(str(project.id))

        cache.delete(cache_key)
        with patch(
            "simulate.services.agent_overview.project_has_traces", return_value=None
        ) as check_none:
            first_none = observe_project_detail(agent)
            second_none = observe_project_detail(agent)
            assert first_none == {
                "id": str(project.id),
                "name": "Cached Observe Project",
                "has_traces": None,
            }
            assert second_none == first_none
            assert check_none.call_count == 2
    finally:
        cache.delete(cache_key)


@pytest.mark.django_db
def test_version_list_context_counts_direct_pinned_and_following_environments(
    organization, workspace
):
    agent = AgentDefinition.objects.create(
        agent_name="Multi Version Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        languages=["en"],
        organization=organization,
        workspace=workspace,
    )
    v1 = agent.create_version(description="v1", commit_message="v1", status="archived")
    v2 = agent.create_version(description="v2", commit_message="v2", status="active")

    def _make_job(**extra):
        return HostedHarnessJob.objects.create(
            organization=organization,
            workspace=workspace,
            run_id=uuid.uuid4(),
            idempotency_key=f"idem-{uuid.uuid4().hex}",
            request_digest="sha256:0",
            schema_version="1.0",
            artifact_level="standard",
            max_artifact_bytes=1024,
            seed=0,
            scenario_count=1,
            deadline_at=timezone.now(),
            payload={},
            state=HostedHarnessJob.State.COMPLETED,
            **extra,
        )

    # 1) Direct agent_version reference on HostedHarnessJob (v1).
    _make_job(agent_version=v1)
    # 2) RunTest pinned to v1 with job.agent_version=None.
    rt_pinned = RunTest.objects.create(
        name="Pinned Run",
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        agent_version=v1,
    )
    _make_job(run_test=rt_pinned)
    # 3) Unpinned RunTest following active version (v2).
    rt_following = RunTest.objects.create(
        name="Following Run",
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
    )
    _make_job(run_test=rt_following)
    # 4) Deleted RunTest must be excluded from both direct and run_test counts.
    rt_deleted = RunTest.objects.create(
        name="Deleted Run",
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        agent_version=v2,
        deleted=True,
    )
    _make_job(run_test=rt_deleted)

    context = version_list_context([v2, v1])
    assert context["environments_count"] == {v1.id: 2, v2.id: 1}
