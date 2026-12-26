"""The tests a topic's sessions became in Simulate, as the topic's page reads
them (tracer.services.topics.loop): an evidence import keeps the topic its
sessions were picked from, and its cases say what became of them. Built on
this app's own environment fixtures."""

from __future__ import annotations

import uuid

import pytest

from model_hub.models.ai_model import AIModel
from simulate.models import EvidenceImport, EvidenceImportCase
from simulate.serializers.evidence_import import EvidenceImportCreateSerializer
from simulate.services.evidence_import import create_evidence_import
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.views.harness_environment import HarnessEnvironmentViewSet
from tracer.models.project import Project
from tracer.models.topics import Topic, TopicStatus
from tracer.services.topics import loop

Status = EvidenceImportCase.Status


@pytest.fixture
def project(environment):
    return Project.objects.create(
        name="Support agent",
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _topic(project, name="Refunds", lens="want", **fields):
    return Topic.objects.create(project=project, lens=lens, name=name, **fields)


def _sent(environment, project, topic, statuses):
    made = EvidenceImport.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        project=project,
        source_kind=EvidenceImport.SourceKind.SESSION,
        selection={loop.TOPIC_KEY: loop.topic_reference(topic)},
    )
    EvidenceImportCase.objects.bulk_create(
        EvidenceImportCase(
            evidence_import=made,
            position=n,
            source_id=str(uuid.uuid4()),
            status=status,
        )
        for n, status in enumerate(statuses)
    )
    return made


@pytest.mark.django_db
class TestTopicTests:
    def test_says_what_became_of_each_session_sent(self, environment, project):
        refunds = _topic(project)
        _sent(environment, project, refunds, [Status.ADDED, Status.REJECTED])
        newest = _sent(
            environment,
            project,
            refunds,
            [
                Status.PENDING,
                Status.QUEUED,
                Status.QUEUED,
                Status.DRAFTED,
                Status.DUPLICATE,
                Status.BLOCKED,
            ],
        )

        [found] = loop.loop_of(project, refunds.id)["tests"]

        assert found["environment_id"] == str(environment.id)
        assert found["environment_name"]
        assert found["import_id"] == str(newest.id)
        assert {
            key: found[key]
            for key in ("sent", "waiting", "drafting", "to_review", "added", "repeated")
        } == {
            "sent": 8,
            "waiting": 1,
            "drafting": 2,
            "to_review": 1,
            "added": 1,
            "repeated": 1,
        }

    def test_belong_to_the_topic_they_were_sent_from(self, environment, project):
        want = _topic(project, "Other")
        short = _topic(project, "Other", lens="short")
        _sent(environment, project, want, [Status.ADDED])

        assert loop.loop_of(project, short.id)["tests"] == []

    def test_a_removed_environment_holds_none(self, environment, project):
        refunds = _topic(project)
        _sent(environment, project, refunds, [Status.ADDED])
        environment.delete()

        assert loop.loop_of(project, refunds.id)["tests"] == []


@pytest.mark.django_db
class TestImportKeepsItsTopic:
    def test_beside_the_filter_it_was_picked_with(self, project):
        refunds = _topic(project)

        kept = HarnessEnvironmentViewSet._selection_with_topic(
            project,
            {"source_type": "trace_session"},
            {"topic_id": refunds.id, "filters": "Status is ERROR"},
        )

        assert kept["source_type"] == "trace_session"
        assert kept[loop.TOPIC_KEY]["topic_id"] == str(refunds.id)
        assert kept[loop.TOPIC_KEY]["filters"] == "Status is ERROR"

    def test_without_a_topic_or_with_one_that_is_gone_it_is_as_before(self, project):
        hidden = _topic(project, status=TopicStatus.HIDDEN)
        keep = HarnessEnvironmentViewSet._selection_with_topic
        assert keep(project, None, None) is None
        assert keep(project, None, {"topic_id": hidden.id, "filters": ""}) is None

    def test_the_page_finds_the_import_made_with_it(self, environment, project, user):
        refunds = _topic(project)
        made, _ = create_evidence_import(
            environment=environment,
            project=project,
            source_kind=EvidenceImport.SourceKind.SESSION,
            source_ids=[str(uuid.uuid4())],
            user=user,
            evidence={},
            selection=HarnessEnvironmentViewSet._selection_with_topic(
                project, None, {"topic_id": refunds.id, "filters": ""}
            ),
        )

        [found] = loop.loop_of(project, refunds.id)["tests"]
        assert (found["import_id"], found["sent"]) == (str(made.id), 1)

    @pytest.mark.parametrize(("kind", "takes"), [("session", True), ("dataset", False)])
    def test_only_an_import_from_observe_takes_one(self, kind, takes):
        serializer = EvidenceImportCreateSerializer(
            data={
                "source_kind": kind,
                "project_id": str(uuid.uuid4()),
                "ids": [str(uuid.uuid4())],
                "topic": {"topic_id": str(uuid.uuid4())},
            }
        )
        serializer.is_valid()
        assert ("topic" not in serializer.errors) is takes
