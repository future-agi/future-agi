"""Regression tests for bounded org-wide test-execution listing, bounded RL episode
transcripts/limits, and chunked hosted-harness manifest artifact validation."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from simulate.models import (
    CallExecution,
    CallTranscript,
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessJob,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.serializers.rl_runs import (
    MAX_EPISODES_WITH_TOOL_CALLS,
    RlRunEpisodesQuerySerializer,
)
from simulate.services.canonical_json import canonical_digest
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_ingestion import ingest_manifest
from simulate.services.rl_runs import (
    MAX_EPISODE_TRANSCRIPT_BYTES,
    MAX_EPISODE_TRANSCRIPT_TURNS,
    TRUNCATED_TRANSCRIPT_MARKER,
    _transcript,
)


@pytest.mark.django_db
def test_org_test_executions_list_caps_calls_skips_transcripts_and_keeps_exact_counts(
    auth_client, organization, workspace
):
    """GET /simulate/api/test-executions/ caps nested calls per execution, executes
    zero CallTranscript queries, and keeps calls_attempted / connected_percentage exact."""
    scenario = Scenarios.objects.create(
        name="Bounded list scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name="Bounded list run",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )
    calls = [
        CallExecution(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            duration_seconds=10 if idx < 20 else 0,
        )
        for idx in range(40)
    ]
    CallExecution.objects.bulk_create(calls)
    # Soft-deleted calls are neither counted nor listed.
    deleted_calls = [
        CallExecution(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            duration_seconds=10,
            deleted=True,
            deleted_at=timezone.now(),
        )
        for _ in range(3)
    ]
    CallExecution.objects.bulk_create(deleted_calls)
    CallTranscript.objects.bulk_create(
        [
            CallTranscript(
                call_execution=call,
                speaker_role=CallTranscript.SpeakerRole.USER,
                content=f"Turn for {call.id}",
                start_time_ms=100,
            )
            for call in calls[:10]
        ]
    )

    with CaptureQueriesContext(connection) as ctx:
        resp = auth_client.get("/simulate/api/test-executions/")

    assert resp.status_code == 200, resp.data
    results = resp.data.get("results", resp.data)
    row = next(item for item in results if str(item["id"]) == str(execution.id))
    assert len(row["calls"]) == 25
    assert row["calls_attempted"] == 40
    assert row["calls_connected_percentage"] == 50.0
    deleted_ids = {str(call.id) for call in deleted_calls}
    assert not deleted_ids & {str(call["id"]) for call in row["calls"]}
    assert all(call["transcripts"] == [] for call in row["calls"])
    transcript_table = CallTranscript._meta.db_table.lower()
    transcript_queries = [
        q["sql"] for q in ctx.captured_queries if transcript_table in q["sql"].lower()
    ]
    assert transcript_queries == []


def test_rl_episodes_query_serializer_bounds_limit_when_tool_calls_included():
    """include_tool_calls=True clamps the default and any explicit limit above the cap
    (released clients send limit=500 and page with next_offset)."""
    default_with_tools = RlRunEpisodesQuerySerializer(
        data={"include_tool_calls": "true"}
    )
    assert default_with_tools.is_valid(), default_with_tools.errors
    assert default_with_tools.validated_data["limit"] == MAX_EPISODES_WITH_TOOL_CALLS

    over_cap = RlRunEpisodesQuerySerializer(
        data={"include_tool_calls": "true", "limit": 500}
    )
    assert over_cap.is_valid(), over_cap.errors
    assert over_cap.validated_data["limit"] == MAX_EPISODES_WITH_TOOL_CALLS

    under_cap = RlRunEpisodesQuerySerializer(
        data={"include_tool_calls": "true", "limit": 10}
    )
    assert under_cap.is_valid(), under_cap.errors
    assert under_cap.validated_data["limit"] == 10

    without_tools = RlRunEpisodesQuerySerializer(
        data={"include_tool_calls": "false", "limit": 500}
    )
    assert without_tools.is_valid(), without_tools.errors
    assert without_tools.validated_data["limit"] == 500


def test_rl_episode_transcript_caps_turns_and_bytes_with_truncation_marker():
    """List-bounded _transcript enforces turn and byte caps with a truncation marker,
    while unbounded _transcript preserves the full conversation."""
    many_lines = [
        SimpleNamespace(speaker_role="user", content=f"turn-{i}")
        for i in range(MAX_EPISODE_TRANSCRIPT_TURNS + 30)
    ]
    call_many = SimpleNamespace(
        _prefetched_objects_cache={"transcripts": many_lines},
        transcripts=SimpleNamespace(all=lambda: many_lines),
        chat_messages=SimpleNamespace(all=lambda: []),
    )
    capped_turns = _transcript(
        call_many,
        max_turns=MAX_EPISODE_TRANSCRIPT_TURNS,
        max_bytes=MAX_EPISODE_TRANSCRIPT_BYTES,
    )
    assert len(capped_turns) == MAX_EPISODE_TRANSCRIPT_TURNS + 1
    assert capped_turns[-1] == TRUNCATED_TRANSCRIPT_MARKER
    assert len(_transcript(call_many)) == MAX_EPISODE_TRANSCRIPT_TURNS + 30

    huge_lines = [
        SimpleNamespace(speaker_role="assistant", content="x" * 40_000)
        for _ in range(5)
    ]
    call_huge = SimpleNamespace(
        _prefetched_objects_cache={"transcripts": huge_lines},
        transcripts=SimpleNamespace(all=lambda: huge_lines),
        chat_messages=SimpleNamespace(all=lambda: []),
    )
    capped_bytes = _transcript(
        call_huge,
        max_turns=MAX_EPISODE_TRANSCRIPT_TURNS,
        max_bytes=MAX_EPISODE_TRANSCRIPT_BYTES,
    )
    assert capped_bytes[-1] == TRUNCATED_TRANSCRIPT_MARKER
    assert len(capped_bytes) < len(huge_lines)


@pytest.mark.django_db
def test_ingest_manifest_validates_artifacts_in_bounded_chunked_queries(
    organization, workspace
):
    """ingest_manifest checks all manifest entries via chunked sha256__in queries
    instead of one query per entry under the attempt row lock."""
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=f"manifest-chunk-{uuid4().hex}",
        request_digest=f"sha256:{'a' * 64}",
        schema_version="1",
        payload={},
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024 * 1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessJob.State.RUNNING,
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessAttempt.State.RUNNING,
        terminal_event_received=True,
        terminal_stage="completed",
    )

    kinds = ["build", "result", "log"] + ["log"] * 57
    artifacts = [
        HostedHarnessArtifact(
            job=job,
            sha256=f"{idx:064x}",
            kind=kind,
            size=100 + idx,
            content_type="application/octet-stream",
            object_key=f"harness/{job.id}/{idx}",
            scenario_key="",
        )
        for idx, kind in enumerate(kinds)
    ]
    HostedHarnessArtifact.no_workspace_objects.bulk_create(artifacts)

    entries = [
        {
            "artifact_id": f"sha256:{art.sha256}",
            "size": art.size,
            "kind": art.kind,
        }
        for art in artifacts
    ]
    unsigned_body = {
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": 1,
        "complete": True,
        "entries": entries,
    }
    body = {**unsigned_body, "digest": canonical_digest(unsigned_body)}

    with (
        patch(
            "simulate.services.hosted_harness_ingestion._signal_terminal_best_effort"
        ),
        CaptureQueriesContext(connection) as ctx,
    ):
        manifest, created = ingest_manifest(attempt, body)

    assert created is True
    assert manifest.complete is True
    artifact_table = HostedHarnessArtifact._meta.db_table.lower()
    artifact_queries = [
        q["sql"] for q in ctx.captured_queries if artifact_table in q["sql"].lower()
    ]
    assert len(artifact_queries) == 1

    # Idempotent retry with the same digest returns created=False.
    retry_manifest, retry_created = ingest_manifest(attempt, body)
    assert retry_created is False
    assert retry_manifest.id == manifest.id

    # Unknown artifact still fails closed with artifact_unknown (422).
    bad_entries = [*entries[:-1], {**entries[-1], "size": entries[-1]["size"] + 1}]
    bad_unsigned = {**unsigned_body, "entries": bad_entries}
    bad_body = {**bad_unsigned, "digest": canonical_digest(bad_unsigned)}
    with pytest.raises(HostedHarnessError) as exc_info:
        ingest_manifest(attempt, bad_body)
    assert exc_info.value.code == "artifact_unknown"
    assert exc_info.value.status_code == 422
