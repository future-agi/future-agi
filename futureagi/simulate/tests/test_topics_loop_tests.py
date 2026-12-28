"""The tests a topic's sessions became in Simulate, as the topic's page reads
them (tracer.services.topics.loop): an evidence import keeps the topic its
sessions were picked from, and its cases say what became of them. Built on
this app's own environment fixtures."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from model_hub.models.ai_model import AIModel
from simulate.models import (
    AgentFixIssueJob,
    AgentFixRun,
    EvidenceImport,
    EvidenceImportCase,
    HarnessSuiteMember,
    HostedHarnessScenario,
)
from simulate.selectors.error_feed_evidence import imported_observe_sources
from simulate.serializers.evidence_import import EvidenceImportCreateSerializer
from simulate.services.evidence_import import create_evidence_import
from simulate.services.harness_versioning import drafts
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    KEYS,
    _environment,
    _fix_run,
)
from simulate.tests.test_agent_fix_services import (
    environment as environment,
)
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_evidence_import_api import _evidence, _observe
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.views.harness_environment import HarnessEnvironmentViewSet
from tracer.models.project import Project
from tracer.models.topics import (
    FactOutcome,
    Topic,
    TopicAssignment,
    TopicSessionFact,
    TopicStatus,
)
from tracer.services.topics import loop, simulations

Status = EvidenceImportCase.Status
ARCHIVED_AT = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)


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


def _counts(found):
    return {key: found[key] for key in ("sent", *loop.TEST_STATES)}


def _sent(environment, project, topic, statuses, *, sources=None, repeats=()):
    """An import of the topic's sessions, one case for each of ``statuses``, as
    drafting and adding leave them. ``sources`` are the sessions' ids and
    ``repeats`` the cases the first of them repeat or were merged into."""
    made = EvidenceImport.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        project=project,
        source_kind=EvidenceImport.SourceKind.SESSION,
        selection={loop.TOPIC_KEY: loop.topic_reference(topic)},
    )
    originals = dict(enumerate(repeats))
    EvidenceImportCase.objects.bulk_create(
        EvidenceImportCase(
            evidence_import=made,
            position=n,
            source_id=sources[n] if sources else str(uuid.uuid4()),
            status=status,
            scenario_key=KEYS[0] if status == Status.ADDED else "",
            environment_hash=environment.environment_version.hash
            if status == Status.DRAFTED
            else "",
            duplicate_of=originals.get(n) if status == Status.DUPLICATE else None,
            merged_into=originals.get(n) if status == Status.MERGED else None,
        )
        for n, status in enumerate(statuses)
    )
    return made


def _archive(environment, *keys, at=ARCHIVED_AT):
    """The scenarios archived as Simulate does it: the suite holds them on."""
    changed = HostedHarnessScenario.no_workspace_objects.filter(
        job=environment, scenario_key__in=keys
    ).update(archived_at=at)
    assert changed == len(keys)


def _unsaved(monkeypatch, made, position):
    """The case at ``position`` is added to the suite, which nobody saved."""
    made.cases.filter(position=position).update(scenario_key="not-saved-yet")
    keys = (KEYS[0], "not-saved-yet")
    suite = SimpleNamespace(
        documents={"scenarios": [{"scenario_key": key} for key in keys]}
    )
    monkeypatch.setattr(
        drafts,
        "fresh_draft",
        lambda environment, piece: suite if piece == "suite" else None,
    )


def _sorted_into(topic, session_id, outcome=FactOutcome.UNRESOLVED):
    """A reading of the session that puts it in the topic."""
    fact = TopicSessionFact.objects.create(
        project=topic.project, unit_id=session_id, outcome=outcome
    )
    TopicAssignment.objects.create(
        project=topic.project,
        lens=topic.lens,
        fact=fact,
        unit_id=session_id,
        started_at=fact.started_at,
        topic=topic,
    )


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
                Status.BLOCKED,
            ],
        )

        [found] = loop.loop_of(project, refunds.id)["tests"]

        assert found["environment_id"] == str(environment.id)
        assert found["environment_name"]
        assert found["import_id"] == str(newest.id)
        assert _counts(found) == {
            "sent": 7,
            "added": 1,
            "to_save": 0,
            "to_review": 1,
            "drafting": 2,
            "waiting": 1,
        }
        # Which of them are in it, so sending more leaves them out.
        assert len(found["held_ids"]) == 5
        assert set(found["left_ids"]) == set(
            EvidenceImportCase.objects.filter(
                status__in=(Status.REJECTED, Status.BLOCKED)
            ).values_list("source_id", flat=True)
        )
        assert found["epoch"] is None

    def test_a_test_nobody_saved_yet_waits_to_be_saved(
        self, environment, project, monkeypatch
    ):
        """Add puts a scenario into the suite's unsaved changes; a run takes the
        saved suite, so it is no test before."""
        refunds = _topic(project)
        made = _sent(environment, project, refunds, [Status.ADDED, Status.ADDED])
        _unsaved(monkeypatch, made, 1)
        # Another topic that shares both of them.
        billing = _topic(project, "Billing", lens="short")
        for source_id in made.cases.values_list("source_id", flat=True):
            _sorted_into(billing, source_id)

        [found] = loop.loop_of(project, refunds.id)["tests"]
        assert (found["added"], found["to_save"]) == (1, 1)
        assert len(found["held_ids"]) == 2

        [shared] = loop.loop_of(project, billing.id)["shared"]
        assert (len(shared["session_ids"]), shared["tests"]) == (2, 1)

    def test_a_session_already_a_test_there_counts_as_one(self, environment, project):
        # Added from Observe, or from another topic, before this one sent it.
        sources = [str(uuid.uuid4()) for _ in range(2)]
        elsewhere = _sent(
            environment,
            project,
            _topic(project, "Billing"),
            [Status.ADDED, Status.DRAFTED],
            sources=sources,
        )
        refunds = _topic(project)
        _sent(
            environment,
            project,
            refunds,
            [Status.DUPLICATE, Status.DUPLICATE],
            sources=sources,
            repeats=elsewhere.cases.order_by("position"),
        )

        [found] = loop.loop_of(project, refunds.id)["tests"]

        assert _counts(found) == {
            "sent": 2,
            "added": 1,
            "to_save": 0,
            "to_review": 1,
            "drafting": 0,
            "waiting": 0,
        }
        # The draft is reviewed in the import that holds it.
        assert found["import_id"] == str(elsewhere.id)

    def test_a_session_sent_twice_counts_once(self, environment, project):
        refunds = _topic(project)
        sources = [str(uuid.uuid4()) for _ in range(3)]
        first = _sent(
            environment, project, refunds, [Status.ADDED] * 3, sources=sources
        )
        _sent(
            environment,
            project,
            refunds,
            [Status.DUPLICATE] * 3,
            sources=sources,
            repeats=first.cases.order_by("position"),
        )

        [found] = loop.loop_of(project, refunds.id)["tests"]

        assert (found["sent"], found["added"]) == (3, 3)

    def test_sessions_of_one_conversation_are_one_draft(self, environment, project):
        """Three sent sessions say the same: one draft to review, not three."""
        refunds = _topic(project)
        first = _sent(environment, project, refunds, [Status.DRAFTED])
        _sent(
            environment,
            project,
            refunds,
            [Status.DUPLICATE, Status.DUPLICATE],
            repeats=[first.cases.get(), first.cases.get()],
        )

        [found] = loop.loop_of(project, refunds.id)["tests"]

        assert (found["sent"], found["to_review"]) == (3, 1)
        assert len(found["held_ids"]) == 3

    def test_a_merged_draft_is_what_the_kept_one_became(self, environment, project):
        refunds = _topic(project)
        kept = _sent(environment, project, refunds, [Status.ADDED])
        once = _sent(
            environment,
            project,
            refunds,
            [Status.MERGED],
            repeats=kept.cases.all(),
        )
        _sent(
            environment,
            project,
            refunds,
            [Status.DUPLICATE],
            repeats=once.cases.all(),
        )

        [found] = loop.loop_of(project, refunds.id)["tests"]

        assert (found["sent"], found["added"]) == (3, 1)

    def test_a_test_removed_from_the_suite_is_none(self, environment, project):
        refunds = _topic(project)
        made = _sent(environment, project, refunds, [Status.ADDED])
        _sent(
            environment,
            project,
            refunds,
            [Status.DUPLICATE],
            repeats=made.cases.all(),
        )
        [found] = loop.loop_of(project, refunds.id)["tests"]
        assert (found["sent"], found["added"]) == (2, 1)

        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id, scenario_key=KEYS[0]
        ).delete()

        [found] = loop.loop_of(project, refunds.id)["tests"]
        assert (found["sent"], found["added"]) == (2, 0)

    def test_an_archived_test_is_none_until_it_is_restored(self, environment, project):
        """The suite holds it on, but no run takes it, wherever it was sent from."""
        refunds, billing = _topic(project), _topic(project, "Billing")
        made = _sent(environment, project, refunds, [Status.ADDED] * 2)
        made.cases.filter(position=1).update(scenario_key=KEYS[1])
        for source_id in made.cases.values_list("source_id", flat=True):
            _sorted_into(billing, source_id)
        shelved = made.cases.get(position=0).source_id
        kept = made.cases.get(position=1).source_id

        def read():
            [own] = loop.loop_of(project, refunds.id)["tests"]
            [there] = loop.loop_of(project, billing.id)["shared"]
            return (
                (own["added"], own["archived"], len(own["held_ids"]), own["left_ids"]),
                (there["tests"], there["session_ids"], there["archived_ids"]),
            )

        both = sorted([shelved, kept])
        assert read() == ((2, 0, 2, []), (2, both, []))

        _archive(environment, KEYS[0])
        assert read() == ((1, 1, 2, []), (1, [kept], [shelved]))
        _archive(environment, KEYS[1])
        assert read() == ((0, 2, 2, []), (0, [], both))
        [there] = loop.loop_of(project, billing.id)["shared"]
        assert there["covers"] is False

        _archive(environment, *KEYS, at=None)
        assert read() == ((2, 0, 2, []), (2, both, []))

    def test_the_session_of_an_archived_test_is_taken_no_second_time(
        self, environment, project, user
    ):
        """So the step does not offer it: restoring the test is how it comes
        back."""
        refunds = _topic(project)
        session_id = str(uuid.uuid4())

        def send():
            with _observe({session_id: evidence}):
                made, _ = create_evidence_import(
                    environment=environment,
                    project=project,
                    source_kind=EvidenceImport.SourceKind.SESSION,
                    source_ids=[session_id],
                    user=user,
                    selection={loop.TOPIC_KEY: loop.topic_reference(refunds)},
                )
            return made.cases.get()

        evidence = _evidence(session_id)
        original = send()
        assert original.status == Status.PENDING
        original.status, original.scenario_key = Status.ADDED, KEYS[0]
        original.save(update_fields=["status", "scenario_key"])
        _archive(environment, KEYS[0])

        repeated = send()
        assert (repeated.status, repeated.duplicate_of_id) == (
            Status.DUPLICATE,
            original.id,
        )
        [found] = loop.loop_of(project, refunds.id)["tests"]
        assert (found["sent"], found["added"], found["archived"]) == (1, 0, 1)
        assert found["left_ids"] == []

    def test_archived_tests_cost_no_read_for_each_session(self, environment, project):
        refunds, billing = _topic(project), _topic(project, "Billing")

        def reads(sessions):
            made = _sent(environment, project, refunds, [Status.ADDED] * sessions)
            for source_id in made.cases.values_list("source_id", flat=True):
                _sorted_into(billing, source_id)
            with CaptureQueriesContext(connection) as asked:
                loop.topic_tests(project, [str(refunds.id)])
                loop.topic_shared(project, [str(billing.id)], [])
            return len(asked)

        _archive(environment, KEYS[0])
        assert reads(1) == reads(12)

    def test_a_draft_of_an_environment_that_changed_waits_for_no_review(
        self, environment, project
    ):
        refunds = _topic(project)
        made = _sent(environment, project, refunds, [Status.DRAFTED, Status.DRAFTED])
        made.cases.filter(position=0).update(environment_hash="an-earlier-one")

        [found] = loop.loop_of(project, refunds.id)["tests"]

        assert (found["sent"], found["to_review"]) == (2, 1)

    def test_belong_to_the_topic_they_were_sent_from(self, environment, project):
        want = _topic(project, "Other")
        short = _topic(project, "Other", lens="short")
        _sent(environment, project, want, [Status.ADDED])

        assert loop.loop_of(project, short.id)["tests"] == []

    def test_a_removed_environment_holds_none(self, environment, project):
        refunds = _topic(project)
        _sent(environment, project, refunds, [Status.ADDED])
        environment.delete()

        found = loop.loop_of(project, refunds.id)
        assert (found["tests"], found["shared"]) == ([], [])

    def test_sessions_there_through_another_topic_are_named(self, environment, project):
        """Simulate takes no session twice, so the topic can't send them."""
        names = ["added", "drafted", "rejected", "went right", "not of the topic"]
        sources = {name: str(uuid.uuid4()) for name in names}
        _sent(
            environment,
            project,
            _topic(project, "Billing"),
            [
                Status.ADDED,
                Status.DRAFTED,
                Status.REJECTED,
                Status.ADDED,
                Status.ADDED,
            ],
            sources=list(sources.values()),
        )
        refunds = _topic(project)
        for name in names[:4]:
            _sorted_into(
                refunds,
                sources[name],
                FactOutcome.RESOLVED
                if name == "went right"
                else FactOutcome.UNRESOLVED,
            )

        found = loop.loop_of(project, refunds.id)

        assert found["tests"] == []
        [shared] = found["shared"]
        assert shared["environment_id"] == str(environment.id)
        assert shared["environment_name"]
        assert shared["session_ids"] == sorted([sources["added"], sources["drafted"]])
        assert shared["tests"] == 1
        # They are those Simulate's own list marks as there.
        assert set(
            imported_observe_sources(
                environment, project, [sources[name] for name in names[:3]]
            )
        ) == set(shared["session_ids"])

    @pytest.mark.parametrize(
        ("lens", "there", "missing", "covers"),
        [
            # Half of all that went wrong, and one fewer.
            ("want", 3, 3, True),
            ("want", 2, 3, False),
            ("short", 3, 3, True),
            # One of a hundred covers nothing; as many as the step sends do.
            ("short", 1, 99, False),
            ("short", loop.HAND_OVER, 60, True),
        ],
    )
    def test_tests_sent_from_elsewhere_stand_for_its_own_where_they_are_enough(
        self, environment, project, lens, there, missing, covers
    ):
        sources = [str(uuid.uuid4()) for _ in range(there)]
        _sent(
            environment,
            project,
            _topic(project, "Billing"),
            [Status.ADDED] * there,
            sources=sources,
        )
        refunds = _topic(project, lens=lens)
        for session_id in (*sources, *(str(uuid.uuid4()) for _ in range(missing))):
            _sorted_into(refunds, session_id)
        if lens == "want":
            # What went right needs no test.
            for _ in range(8):
                _sorted_into(refunds, str(uuid.uuid4()), FactOutcome.RESOLVED)

        [shared] = loop.loop_of(project, refunds.id)["shared"]

        assert (shared["tests"], shared["covers"]) == (there, covers)

    def test_of_many_environments_the_ones_sent_to_last_are_read(
        self, environment, project, user, workspace, storage, monkeypatch
    ):
        monkeypatch.setattr(loop, "MAX_IMPORTS", 1)
        other = _environment(user, workspace, "other-env", storage)
        refunds, billing = _topic(project), _topic(project, "Billing")
        # By their ids the one sent to last comes last.
        for one in sorted((environment, other), key=lambda one: one.id):
            made = _sent(one, project, billing, [Status.ADDED])
            _sorted_into(refunds, made.cases.get().source_id)

        [shared] = loop.loop_of(project, refunds.id)["shared"]

        assert shared["environment_id"] == str(made.environment_id)

    def test_sessions_the_topic_sent_itself_are_not_shared(self, environment, project):
        refunds = _topic(project)
        made = _sent(environment, project, refunds, [Status.ADDED, Status.DRAFTED])
        for source_id in made.cases.values_list("source_id", flat=True):
            _sorted_into(refunds, source_id)

        assert loop.loop_of(project, refunds.id)["shared"] == []

    @pytest.mark.parametrize(
        ("run_state", "said"),
        [
            (AgentFixRun.State.RUNNING, "running"),
            (AgentFixRun.State.READY, "won"),
            (AgentFixRun.State.NO_IMPROVEMENT, "no_fix"),
            (AgentFixRun.State.OUT_OF_BUDGET, "ended"),
        ],
    )
    def test_says_how_the_epoch_on_them_stands(
        self, environment, source_run, project, run_state, said
    ):
        refunds = _topic(project)
        made = _sent(environment, project, refunds, [Status.ADDED])
        job = AgentFixIssueJob.no_workspace_objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            evidence_import=made,
        )
        # Asked for, and nothing measured yet.
        assert loop.loop_of(project, refunds.id)["tests"][0]["epoch"] is None

        job.fix_run = _fix_run(source_run, state=run_state)
        job.save(update_fields=["fix_run"])

        assert loop.loop_of(project, refunds.id)["tests"][0]["epoch"] == {
            "state": said,
            "fix_run_id": str(job.fix_run_id),
            "import_id": str(made.id),
        }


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

    def test_sessions_picked_beside_the_topics_are_not_its_own(
        self, environment, project, user
    ):
        """One more was ticked in Simulate: the topic's page counts its own, and
        no more, and the other is there for whoever has it."""
        refunds = _topic(project)
        own, other = (str(uuid.uuid4()) for _ in range(2))
        body = EvidenceImportCreateSerializer(
            data={
                "source_kind": "session",
                "project_id": str(project.id),
                "ids": [own, other],
                "topic": {"topic_id": str(refunds.id), "source_ids": [own]},
            }
        )
        body.is_valid(raise_exception=True)
        selection = HarnessEnvironmentViewSet._selection_with_topic(
            project, None, body.validated_data["topic"]
        )
        made, _ = create_evidence_import(
            environment=environment,
            project=project,
            source_kind=EvidenceImport.SourceKind.SESSION,
            source_ids=[own, other],
            user=user,
            evidence={},
            selection=selection,
        )
        assert made.cases.count() == 2

        [found] = loop.loop_of(project, refunds.id)["tests"]
        assert (found["import_id"], found["sent"]) == (str(made.id), 1)
        assert [*found["held_ids"], *found["left_ids"]] == [own]

    @pytest.mark.parametrize(("others", "whose"), [(1, True), (2, False)])
    def test_a_fix_is_the_topics_where_half_of_what_it_was_tried_on_is(
        self, environment, project, others, whose
    ):
        refunds = _topic(project)
        made = _sent(environment, project, refunds, [Status.ADDED] * (1 + others))
        own = made.cases.get(position=0).source_id
        _sorted_into(refunds, own)
        made.selection = {
            loop.TOPIC_KEY: loop.topic_reference(refunds, source_ids=[own])
        }
        made.save(update_fields=["selection"])
        run = {
            "fix_run_id": str(uuid.uuid4()),
            "import_id": str(made.id),
            "environment_id": str(environment.id),
            "finished_at": made.created_at,
            "with_fix": 0.84,
            "was": 0.2,
            "cases": 40,
        }

        with patch.object(simulations, "_finished_runs", return_value=[run]):
            found = simulations.simulation_results(project, "want")

        assert [(one["topic_id"], one["held"], one["tried"]) for one in found] == (
            [(str(refunds.id), 1, 2)] if whose else []
        )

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
