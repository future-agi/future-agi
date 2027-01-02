"""Opt-in project discovery, local model selection and replay safety."""

from datetime import timedelta

import numpy as np
import pytest
from django.utils import timezone

from ee.agenthub.insights import clustering, units
from ee.agenthub.topics import basic, discover, drain, embed, map_job, naming, read
from model_hub.models.ai_model import AIModel
from tfc.temporal.topics import enable
from tracer.models.project import Project
from tracer.models.topics import Topic, TopicAssignment, TopicConfig, TopicMapPoint
from tracer.services import instant_eval_rows
from tracer.services.topics import store


@pytest.fixture
def observe_project(organization, workspace):
    return Project.objects.create(
        organization=organization,
        workspace=workspace,
        name="Topics live",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def test_local_embeddings_never_use_configured_paid_provider(monkeypatch):
    monkeypatch.delenv("TOPICS_LOCAL_MODEL_DIR", raising=False)
    monkeypatch.setattr(embed, "configured_provider_model", lambda: "some-model")
    monkeypatch.setattr(embed, "_serving", lambda texts: None)
    monkeypatch.setattr(
        embed, "_provider", lambda *_: pytest.fail("provider in basic mode")
    )
    vector, tag = embed.embed_texts(["billing statement"], local_only=True)
    assert tag == embed.HASH_MODEL
    assert np.linalg.norm(vector[0]) == pytest.approx(1)
    with pytest.raises(discover.EmbeddingsUnavailable):
        embed.embed_texts(
            ["billing statement"], model="provider:some-model", local_only=True
        )


def test_basic_terms_scrub_before_extracting_the_prompt(monkeypatch):
    monkeypatch.setattr(
        basic.summarise, "_redacted", lambda _: "[Turn 1] User: Find refund"
    )
    answer = basic.local_reading("[Turn 1] User: Secret", ["want"], redact_pii=True)
    assert "refund" in answer["summary"]
    assert "secret" not in str(answer).lower()
    assert not answer["evidence"]


@pytest.mark.django_db
def test_source_fence_refuses_a_deleted_source_or_disabled_project(observe_project):
    project = observe_project
    config = TopicConfig.objects.create(project=project, enabled=True, status="live")
    TopicConfig.objects.filter(pk=config.pk).update(enabled=False, status="off")
    with pytest.raises(RuntimeError, match="configuration changed"):
        store.lock_for_write(project, config)
    type(project)._base_manager.filter(pk=project.pk).update(
        analysis_source_generation=project.analysis_source_generation + 1
    )
    with pytest.raises(RuntimeError, match="source data changed"):
        store.lock_for_write(project, config)


@pytest.mark.django_db
def test_basic_discovery_to_layout_and_incremental_assignment(
    observe_project, monkeypatch
):
    """Only the source transport and authorization are stubbed.

    Includes actual topic clustering, keyword names, persistence, t-SNE,
    incremental assignment, layout placement, and a duplicate batch.
    """
    project = observe_project
    config = TopicConfig.objects.create(
        project=project,
        enabled=True,
        basic_only=True,
        reading_mode="basic",
        status="backfilling",
        lenses=["want"],
        readiness_s=0,
    )
    now = timezone.now()
    intents = [
        "refund status",
        "invoice billing",
        "password reset",
        "delivery tracking",
    ]
    ids = [f"example-{i:03}" for i in range(48)]

    def load(project_id, batch, **kwargs):
        assert str(project_id) == str(project.id)
        return {
            key: units.UnitText(
                unit_id=key,
                time=now - timedelta(days=1),
                source_created_at=now - timedelta(hours=23),
                content=f"[Turn 1] User: Please help with {intents[int(key[-3:]) % 4]}",
            )
            for key in batch
        }

    def no_paid_call(*args, **kwargs):
        pytest.fail("Unexpected model or billing call on a basic project")

    monkeypatch.setattr(enable, "require_topics", lambda org: None)
    monkeypatch.setattr(enable, "_map_on", lambda org: False)
    monkeypatch.setattr(enable, "_unit_data", lambda *args: ({}, {}, {}))
    monkeypatch.setattr(enable, "_cap_reached", no_paid_call)
    monkeypatch.setattr(enable, "_charge", no_paid_call)
    monkeypatch.setattr(enable, "_discover", lambda: discover)
    monkeypatch.setattr(drain, "_billing", no_paid_call)
    monkeypatch.setattr(drain, "_unit_data", lambda *args: ({}, {}, {}))
    monkeypatch.setattr(drain, "_map_on", lambda org: False)
    monkeypatch.setattr(embed, "_serving", lambda texts: None)
    monkeypatch.setattr(embed, "_provider", no_paid_call)
    monkeypatch.setattr(read, "read_unit", no_paid_call)
    monkeypatch.setattr(naming, "name_group", no_paid_call)
    monkeypatch.setattr(clustering, "organise", no_paid_call)
    monkeypatch.setattr(units, "load_sessions", load)
    monkeypatch.setattr(discover, "_retention_cutoff", lambda pid: None)
    monkeypatch.setattr(
        instant_eval_rows,
        "count_population",
        lambda *args: instant_eval_rows.Population(
            len(ids), False, now - timedelta(days=5), now, []
        ),
    )
    monkeypatch.setattr(
        instant_eval_rows,
        "pick_rows",
        lambda *args, **kw: list(zip(ids, range(len(ids)), strict=True)),
    )

    start = {
        "project_id": str(project.id),
        "organization_id": str(project.organization_id),
    }
    result = enable.run_enable_discover(start)
    assert result["topics"] == len(intents)
    assert result["sampled"] == len(ids)
    config.refresh_from_db()
    assert config.embed_model in {embed.HASH_MODEL, embed.LOCAL_MODEL}
    assert config.reading_mode == "basic"
    assert Topic.objects.filter(project=project, named_by="keywords").count() == len(
        intents
    )
    assert store.facts(project).count() == len(ids)
    assert store.assignments(project, "want").count() == len(ids)
    assert enable.run_enable_discover(start)["sampled"] == 0
    assert enable.run_finish(start)["status"] == "live"
    assert map_job.layout_lens(str(project.pk), "want")["points"] == len(ids)
    assert TopicMapPoint.objects.filter(project=project, lens="want").count() == len(
        ids
    )
    assert (
        drain.drain_units(project.id, ["example-048"], reason="backfill")["read"] == 1
    )
    assert (
        drain.drain_units(project.id, ["example-048"], reason="backfill")["read"] == 0
    )
    initial = TopicAssignment.objects.get(project=project, lens="want", unit_id=ids[0])
    added = TopicAssignment.objects.get(
        project=project, lens="want", unit_id="example-048"
    )
    assert initial.topic_id and initial.topic_id == added.topic_id
    assert map_job.place_lens(project.pk, "want")["placed"] == 1
    assert map_job.place_lens(project.pk, "want")["placed"] == 0
