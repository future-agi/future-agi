"""Error Feed list, detail, and overview expose the project's raw voice_provider."""

import uuid
from unittest.mock import patch

import pytest

from model_hub.models.ai_model import AIModel
from simulate.models.agent_definition import AgentDefinition, AgentTypeChoices
from tracer.models.observability_provider import (
    ObservabilityProvider,
    ProviderChoices,
)
from tracer.models.project import Project
from tracer.models.trace_error_analysis import ClusterSource, TraceErrorGroup
from tracer.queries import feed
from tracer.serializers.feed import (
    FeedDetailCoreSerializer,
    FeedListRowSerializer,
    OverviewResponseSerializer,
)

pytestmark = pytest.mark.django_db


def _make_voice_project(organization, workspace, provider_choice: str):
    project = Project.no_workspace_objects.create(
        name=f"voice-{provider_choice}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    obs_provider = ObservabilityProvider.no_workspace_objects.create(
        project=project,
        provider=provider_choice,
        enabled=True,
        organization=organization,
        workspace=workspace,
        metadata={},
    )
    AgentDefinition.objects.create(
        agent_name=f"voice-agent-{provider_choice}-{uuid.uuid4().hex[:6]}",
        description="Voice agent",
        agent_type=AgentTypeChoices.VOICE,
        inbound=True,
        organization=organization,
        workspace=workspace,
        observability_provider=obs_provider,
    )
    return project


def _make_cluster(project, cluster_id: str) -> TraceErrorGroup:
    return TraceErrorGroup.objects.create(
        project=project,
        cluster_id=cluster_id,
        source=ClusterSource.SCANNER,
        issue_group="Voice issue",
        error_type="Voice error",
        error_count=1,
        total_events=1,
        unique_traces=1,
    )


@pytest.mark.parametrize(
    "provider_choice",
    [
        ProviderChoices.VAPI,
        ProviderChoices.RETELL,
        ProviderChoices.LIVEKIT,
        ProviderChoices.OTHERS,
    ],
)
def test_feed_list_and_detail_preserve_raw_voice_provider(
    organization, workspace, provider_choice
):
    project = _make_voice_project(organization, workspace, provider_choice)
    cluster = _make_cluster(project, f"S-VP-{uuid.uuid4().hex[:8]}")

    with (
        patch.object(feed, "_page_members", return_value=({}, {})),
        patch.object(feed, "_fetch_trends_batch", return_value={}),
        patch.object(feed, "_fetch_users_affected_batch", return_value={}),
        patch.object(feed, "_fetch_sessions_batch", return_value={}),
        patch.object(feed, "_fetch_latest_trace_id_batch", return_value={}),
    ):
        listed = feed.list_clusters([str(project.id)])
        detail = feed.get_cluster_detail(cluster.cluster_id, [str(project.id)])

    assert len(listed.data) == 1
    row_data = FeedListRowSerializer(listed.data[0]).data
    assert row_data["modality"] == "voice"
    assert row_data["voice_provider"] == provider_choice

    assert detail is not None
    detail_data = FeedDetailCoreSerializer(detail).data
    assert detail_data["row"]["modality"] == "voice"
    assert detail_data["row"]["voice_provider"] == provider_choice


def test_non_voice_project_has_null_voice_provider(observe_project):
    cluster = _make_cluster(observe_project, f"S-TXT-{uuid.uuid4().hex[:8]}")

    with (
        patch.object(feed, "_page_members", return_value=({}, {})),
        patch.object(feed, "_fetch_trends_batch", return_value={}),
        patch.object(feed, "_fetch_users_affected_batch", return_value={}),
        patch.object(feed, "_fetch_sessions_batch", return_value={}),
        patch.object(feed, "_fetch_latest_trace_id_batch", return_value={}),
    ):
        listed = feed.list_clusters([str(observe_project.id)])
        detail = feed.get_cluster_detail(cluster.cluster_id, [str(observe_project.id)])

    assert len(listed.data) == 1
    assert listed.data[0].modality == "text"
    assert listed.data[0].voice_provider is None
    assert detail is not None
    assert detail.row.modality == "text"
    assert detail.row.voice_provider is None


@pytest.mark.parametrize(
    "provider_choice",
    [ProviderChoices.RETELL, ProviderChoices.LIVEKIT],
)
def test_overview_exposes_project_voice_provider(
    organization, workspace, provider_choice
):
    project = _make_voice_project(organization, workspace, provider_choice)
    cluster = _make_cluster(project, f"S-OV-{uuid.uuid4().hex[:8]}")

    with (
        patch.object(feed, "_fetch_events_over_time", return_value=([], 0)),
        patch.object(
            feed, "_fetch_pattern_summary", return_value=feed.PatternSummary()
        ),
        patch.object(feed, "_fetch_success_trace_pass_reel", return_value=[]),
        patch.object(feed, "_cluster_highlight_terms", return_value=[]),
        patch.object(feed, "_fetch_representative_traces", return_value=[]),
        patch.object(feed, "_feed_recording_gate"),
    ):
        overview = feed.get_overview(cluster.cluster_id, [str(project.id)])

    assert overview is not None
    data = OverviewResponseSerializer(overview).data
    assert data["voice_provider"] == provider_choice
