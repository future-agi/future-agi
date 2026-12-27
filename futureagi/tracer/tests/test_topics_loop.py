"""What Close the loop made for a topic, found again by the topic's id: GET
/tracer/topics/<topic_id>/loop/, the read behind it, and the dataset route
that keeps the topic with what it makes. The tests a topic's sessions became
in Simulate are read in simulate/tests/test_topics_loop_tests.py."""

from __future__ import annotations

import threading
import uuid
from datetime import timedelta
from importlib import import_module
from unittest.mock import patch

import pytest
from django.conf import settings as django_settings
from django.db import connection, transaction
from django.urls import path
from django.utils import timezone
from rest_framework import status

from model_hub.models.develop_dataset import Dataset, Row
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.instant_eval import InstantEvalRun
from tracer.models.observation_span import EvalLogger, EvalTargetType
from tracer.models.topics import FactOutcome, Topic, TopicStatus
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    TraceErrorGroup,
)
from tracer.models.trace_session import TraceSession
from tracer.services.topics import loop, store
from tracer.tests import _topics
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.views.dataset import _locked_topic_dataset
from tracer.views.topics.loop import TopicLoopView

NEW_DATASET = "/tracer/dataset/add_to_new_dataset/"

urlpatterns = [
    path("loop-under-test/<uuid:topic_id>/", TopicLoopView.as_view()),
    *import_module(django_settings.ROOT_URLCONF).urlpatterns,
]


def _question(project, template, text):
    return CustomEvalConfig.objects.create(
        name=f"{text[:40]} {uuid.uuid4().hex[:6]}",
        project=project,
        eval_template=template,
        config={"instant_eval": {"question": text, "unit": "sessions"}},
        mapping={"transcript": "transcript"},
        filters={},
    )


def _task(project, config, *, topic=None, **fields):
    filters = {"project_id": str(project.id)}
    if topic is not None:
        filters["instant_topic"] = {"lens": topic.lens, "topic_id": str(topic.id)}
    task = EvalTask.objects.create(
        project=project,
        name=fields.pop("name", "Instant eval"),
        filters={**filters, **fields.pop("filters", {})},
        sampling_rate=100,
        run_type=fields.pop("run_type", RunType.HISTORICAL),
        row_type="sessions",
        status=fields.pop("status", EvalTaskStatus.COMPLETED),
        last_run=timezone.now(),
    )
    task.evals.set([config])
    return task


def _eval_for(project, template, topic, *, text="Was it right?", **live):
    """What Create eval leaves: a run on the topic and its live task."""
    config = _question(project, template, text)
    run = _task(project, config, topic=topic)
    task = _task(
        project,
        config,
        **{
            "run_type": RunType.CONTINUOUS,
            "status": EvalTaskStatus.RUNNING,
            **live,
        },
    )
    return run, task


def _dataset_for(topic, **fields):
    reference = {
        **loop.topic_reference(topic, rows=fields.pop("expected", 0)),
        **fields.pop("reference", {}),
    }
    return Dataset.no_workspace_objects.create(
        name=fields.pop("name", f"{topic.name} · cases from Dec 14"),
        organization_id=topic.project.organization_id,
        workspace_id=topic.project.workspace_id,
        metadata={loop.TOPIC_KEY: reference},
        **fields,
    )


class TestCaseResult:
    pytestmark = [pytest.mark.unit]

    @pytest.mark.parametrize(
        ("outcome", "result"),
        [
            (FactOutcome.RESOLVED, loop.RIGHT),
            (FactOutcome.UNCLEAR, loop.UNCLEAR),
            (FactOutcome.UNRESOLVED, loop.WRONG),
            (FactOutcome.ESCALATED, loop.WRONG),
            (FactOutcome.ABANDONED, loop.WRONG),
            (FactOutcome.PARTIALLY_RESOLVED, loop.WRONG),
        ],
    )
    def test_a_request_is_judged_by_how_it_ended(self, outcome, result):
        assert loop.case_result("want", outcome) == result

    @pytest.mark.parametrize("outcome", list(FactOutcome))
    def test_every_session_of_a_shortfall_went_wrong(self, outcome):
        assert loop.case_result("short", outcome) == loop.WRONG


@pytest.mark.django_db
class TestEval:
    def test_is_found_by_the_topic_its_question_was_asked_of(
        self, observe_project, eval_template
    ):
        refunds = _topics.topic(observe_project, "Refunds")
        _, live = _eval_for(observe_project, eval_template, refunds)

        found = loop.loop_of(observe_project, refunds.id)["eval"]

        assert found["id"] == str(live.id)
        assert found["question"] == "Was it right?"
        assert (found["status"], found["shared"]) == ("running", False)

    def test_a_topic_of_the_same_name_has_none(self, observe_project, eval_template):
        want = _topics.topic(observe_project, "Other")
        short = _topics.topic(observe_project, "Other", lens="short")
        _eval_for(observe_project, eval_template, want)

        assert loop.loop_of(observe_project, short.id)["eval"] is None

    def test_a_renamed_topic_keeps_it(self, observe_project, eval_template):
        refunds = _topics.topic(observe_project, "Refunds")
        _, live = _eval_for(observe_project, eval_template, refunds)
        Topic.objects.filter(id=refunds.id).update(name="Money back")

        assert loop.loop_of(observe_project, refunds.id)["eval"]["id"] == str(live.id)

    def test_a_topic_merged_into_another_brings_it(
        self, observe_project, eval_template
    ):
        old = _topics.topic(observe_project, "Refund status")
        kept = _topics.topic(observe_project, "Refunds")
        _, live = _eval_for(observe_project, eval_template, old)
        Topic.objects.filter(id=old.id).update(
            status=TopicStatus.MERGED, merged_into=kept
        )

        assert loop.loop_of(observe_project, kept.id)["eval"]["id"] == str(live.id)

    def test_stays_when_its_run_is_cleared_from_history(
        self, observe_project, eval_template
    ):
        refunds = _topics.topic(observe_project, "Refunds")
        run, live = _eval_for(observe_project, eval_template, refunds)
        run.delete()

        assert loop.loop_of(observe_project, refunds.id)["eval"]["id"] == str(live.id)

    def test_says_it_is_paused_and_prefers_one_that_answers(
        self, observe_project, eval_template
    ):
        refunds = _topics.topic(observe_project, "Refunds")
        _eval_for(observe_project, eval_template, refunds, status=EvalTaskStatus.PAUSED)
        assert loop.loop_of(observe_project, refunds.id)["eval"]["status"] == "paused"

        _, live = _eval_for(observe_project, eval_template, refunds, text="Another?")
        EvalTask.objects.filter(id=live.id).update(
            created_at=timezone.now() - timedelta(days=2)
        )
        assert loop.loop_of(observe_project, refunds.id)["eval"]["id"] == str(live.id)

    def test_of_two_paused_ones_it_is_the_one_that_answered_last(
        self, observe_project, eval_template
    ):
        """A question that was changed and changed back leaves two: the older
        one answers again from then on, and is the topic's once it is paused."""
        refunds = _topics.topic(observe_project, "Refunds")
        made = timezone.now() - timedelta(days=3)
        both = {}
        for days, text in enumerate(("Was it right?", "Another?")):
            _, live = _eval_for(
                observe_project, eval_template, refunds, text=text, status="paused"
            )
            both[text] = live.id
            EvalTask.objects.filter(id=live.id).update(
                created_at=made + timedelta(days=days), start_time=None
            )

        def shown():
            found = loop.loop_of(observe_project, refunds.id)["eval"]
            return found["question"], found["status"]

        assert shown() == ("Another?", "paused")
        # A share set in Tasks brings back no question that was replaced.
        EvalTask.objects.filter(id=both["Another?"]).update(sampling_rate=20)
        assert shown() == ("Another?", "paused")
        EvalTask.objects.filter(id=both["Was it right?"]).update(
            start_time=made + timedelta(days=2)
        )
        assert shown() == ("Was it right?", "paused")
        # One that answers comes before both, whichever began last.
        EvalTask.objects.filter(id=both["Another?"]).update(status="running")
        assert shown() == ("Another?", "running")

    def test_one_whose_sampling_was_lowered_is_still_the_topics(
        self, observe_project, eval_template
    ):
        refunds = _topics.topic(observe_project, "Refunds")
        _, every = _eval_for(observe_project, eval_template, refunds)

        def read():
            found = loop.loop_of(observe_project, refunds.id)["eval"]
            return found["id"], found["sampling_rate"]

        assert read() == (str(every.id), 100)
        EvalTask.objects.filter(id=every.id).update(sampling_rate=20)
        assert read() == (str(every.id), 20)
        # A rule of its own has no one rate.
        EvalTask.objects.filter(id=every.id).update(sampling_policy={"rules": []})
        assert read() == (str(every.id), None)

        # One that answers them all comes first, though it is older.
        _, older = _eval_for(observe_project, eval_template, refunds, text="Another?")
        EvalTask.objects.filter(id=older.id).update(
            created_at=timezone.now() - timedelta(days=2)
        )
        assert read() == (str(older.id), 100)

    def test_one_that_is_gone_or_answers_other_sessions_is_none(
        self, observe_project, eval_template
    ):
        refunds = _topics.topic(observe_project, "Refunds")
        narrower = {
            "filters": [{"column_id": "status", "filter_config": {"filter_value": "x"}}]
        }
        _eval_for(observe_project, eval_template, refunds, filters=narrower)
        _, removed = _eval_for(observe_project, eval_template, refunds, text="Two?")
        removed.delete()
        _eval_for(
            observe_project,
            eval_template,
            refunds,
            text="Three?",
            status=EvalTaskStatus.FAILED,
        )

        assert loop.loop_of(observe_project, refunds.id)["eval"] is None

    def test_says_when_another_topic_asked_the_same_and_which_run_answers(
        self, observe_project, eval_template
    ):
        refunds = _topics.topic(observe_project, "Refunds")
        orders = _topics.topic(observe_project, "Orders")
        run, live = _eval_for(observe_project, eval_template, refunds)
        config = live.evals.get()
        EvalTask.objects.filter(id=run.id).update(status=EvalTaskStatus.RUNNING)
        assert loop.loop_of(observe_project, refunds.id)["eval"]["run_id"] == str(
            run.id
        )

        _task(observe_project, config, topic=orders, status=EvalTaskStatus.RUNNING)
        _task(observe_project, config, topic=refunds, status=EvalTaskStatus.RUNNING)

        found = loop.loop_of(observe_project, refunds.id)["eval"]
        assert found["shared"] is True
        # Neither the other topic's run nor one somebody started later is the
        # step's to stop.
        assert found["run_id"] == str(run.id)

        EvalTask.objects.filter(id=run.id).update(status=EvalTaskStatus.COMPLETED)
        found = loop.loop_of(observe_project, refunds.id)["eval"]
        # Nothing left to stop, and its answers are still there to read.
        assert (found["run_id"], found["answers_id"]) == (None, str(run.id))

    def test_one_that_answers_from_now_again_goes_with_its_newest_run(
        self, observe_project, eval_template
    ):
        """A change back to an earlier question reads the topic anew and has
        that question's live task answer from then on."""
        refunds = _topics.topic(observe_project, "Refunds")
        first, live = _eval_for(observe_project, eval_template, refunds)
        again = _task(
            observe_project,
            live.evals.get(),
            topic=refunds,
            status=EvalTaskStatus.RUNNING,
        )

        def read():
            found = loop.loop_of(observe_project, refunds.id)["eval"]
            return found["run_id"], found["answers_id"]

        # Until then it is a run somebody started on their own.
        assert read() == (None, str(first.id))
        EvalTask.objects.filter(id=live.id).update(start_time=timezone.now())
        assert read() == (str(again.id), str(again.id))

    def test_is_shared_while_ask_holds_a_run_of_its_question(
        self, observe_project, eval_template
    ):
        """Asked in Ask of the whole project and kept answering, the question
        has the topic's live task: there is one for a question."""
        refunds = _topics.topic(observe_project, "Refunds")
        _, live = _eval_for(observe_project, eval_template, refunds)

        def shared():
            found = loop.loop_of(observe_project, refunds.id)["eval"]
            assert found["id"] == str(live.id)
            return found["shared"]

        asked = _task(observe_project, live.evals.get())
        assert shared() is True
        asked.delete()
        assert shared() is False

    def test_says_what_goes_when_it_is_deleted(self, observe_project, eval_template):
        """The answers it gave to new sessions, and the issue made of them; not
        those of its run on the topic, which stay."""
        refunds = _topics.topic(observe_project, "Refunds")
        run, live = _eval_for(observe_project, eval_template, refunds)
        config = live.evals.get()
        issue = TraceErrorGroup.objects.create(
            project=observe_project,
            cluster_id="E-REFUNDS",
            error_type=config.name,
            source=ClusterSource.EVAL,
            eval_target_type=EvalTargetType.SESSION,
            eval_config=config,
        )
        for n, (task, entry) in enumerate(
            (
                (live, "completed"),
                (live, "completed"),
                (live, "pending"),
                (run, "completed"),
            )
        ):
            session = TraceSession.objects.create(project=observe_project, name=f"s{n}")
            answer = EvalLogger.objects.create(
                trace_session=session,
                custom_eval_config=config,
                target_type=EvalTargetType.SESSION,
                eval_task_id=str(task.id),
                status=entry,
            )
            if n == 0:
                ErrorClusterTraces.objects.create(
                    cluster=issue, trace_session=session, eval_logger=answer
                )

        found = loop.loop_of(observe_project, refunds.id)["eval"]

        assert found["answers"] == 2
        assert (found["issues"], found["issue_count"]) == (["E-REFUNDS"], 1)

    def test_names_who_made_it(self, observe_project, eval_template, user):
        refunds = _topics.topic(observe_project, "Refunds")
        run, _ = _eval_for(observe_project, eval_template, refunds)
        assert loop.loop_of(observe_project, refunds.id)["eval"]["made_by"] is None

        InstantEvalRun.objects.create(
            eval_task=run,
            project=observe_project,
            organization=observe_project.organization,
            created_by=user,
            unit="sessions",
            row_type="sessions",
        )

        assert loop.loop_of(observe_project, refunds.id)["eval"]["made_by"] == {
            "id": str(user.id),
            "name": user.name,
        }


@pytest.mark.django_db
class TestDataset:
    def test_is_found_by_the_topic_and_never_by_its_name(
        self, observe_project, organization, workspace
    ):
        want = _topics.topic(observe_project, "Other")
        short = _topics.topic(observe_project, "Other", lens="short")
        made = _dataset_for(want)
        # A dataset someone named like the step's own.
        Dataset.no_workspace_objects.create(
            name="Other · cases from Dec 15",
            organization=organization,
            workspace=workspace,
        )

        assert loop.loop_of(observe_project, want.id, workspace=workspace)["dataset"][
            "id"
        ] == str(made.id)
        assert (
            loop.loop_of(observe_project, short.id, workspace=workspace)["dataset"]
            is None
        )

    def test_a_renamed_topic_keeps_it(self, observe_project, workspace, user):
        refunds = _topics.topic(observe_project, "Refunds")
        made = _dataset_for(
            refunds, reference={"filters": "Status is ERROR"}, user=user
        )
        Topic.objects.filter(id=refunds.id).update(name="Money back")

        found = loop.loop_of(observe_project, refunds.id, workspace=workspace)[
            "dataset"
        ]
        assert found["id"] == str(made.id)
        assert found["filters"] == "Status is ERROR"
        assert found["made_by"] == {"id": str(user.id), "name": user.name}

    def test_says_it_is_filling_until_its_rows_are_in(self, observe_project, workspace):
        refunds = _topics.topic(observe_project, "Refunds")
        made = _dataset_for(refunds, expected=2)

        def read():
            found = loop.loop_of(observe_project, refunds.id, workspace=workspace)
            return found["dataset"]

        Row.objects.create(dataset=made, order=0)
        assert (read()["rows"], read()["expected_rows"]) == (1, 2)
        assert read()["filling"] is True

        # Rows that never came are not on their way for ever.
        Dataset.no_workspace_objects.filter(id=made.id).update(
            created_at=timezone.now() - timedelta(hours=1)
        )
        assert read()["filling"] is False

        Dataset.no_workspace_objects.filter(id=made.id).update(
            created_at=timezone.now()
        )
        Row.objects.create(dataset=made, order=1)
        assert (read()["rows"], read()["filling"]) == (2, False)

    def test_its_page_says_how_many_rows_are_to_come(
        self, auth_client, observe_project
    ):
        made = _dataset_for(_topics.topic(observe_project, "Refunds"), expected=2)

        def read():
            url = f"/model-hub/develops/{made.id}/get-dataset-table/"
            return auth_client.get(url).json()["result"]["metadata"]

        Row.objects.create(dataset=made, order=0)
        assert (read()["total_rows"], read()["expected_rows"]) == (1, 2)

        Row.objects.create(dataset=made, order=1)
        assert read()["total_rows"] == 2
        assert "expected_rows" not in read()

    def test_a_row_somebody_deleted_did_come_in(self, observe_project, workspace):
        refunds = _topics.topic(observe_project, "Refunds")
        made = _dataset_for(refunds, expected=5)

        def read():
            found = loop.loop_of(observe_project, refunds.id, workspace=workspace)
            dataset = found["dataset"]
            return dataset["rows"], dataset["expected_rows"], dataset["filling"]

        rows = [Row.objects.create(dataset=made, order=n) for n in range(4)]
        # As Datasets deletes them.
        Row.objects.filter(id__in=[rows[0].id, rows[1].id]).update(deleted=True)
        # One is still to come, not three.
        assert read() == (2, 3, True)
        Row.objects.create(dataset=made, order=4)
        assert read() == (3, 3, False)


@pytest.mark.django_db
class TestReadings:
    def test_a_unit_says_how_it_went_and_what_went_wrong(self, observe_project):
        wrong, right, unread = (str(uuid.uuid4()) for _ in range(3))
        for unit_id, outcome in (
            (wrong, FactOutcome.ESCALATED),
            (right, FactOutcome.RESOLVED),
        ):
            store.upsert_fact(
                observe_project,
                "sessions",
                unit_id,
                started_at=timezone.now(),
                outcome=outcome,
                lens_readings={"short": {"answer": "Said it was done too early"}},
            )

        found = loop.readings_for_units(
            observe_project.id, "want", [wrong.upper(), right, unread, None]
        )

        assert found == {
            wrong: {
                loop.RESULT_FIELD: "Went wrong",
                loop.OUTCOME_FIELD: "Escalated",
                loop.FAILURE_FIELD: "Said it was done too early",
            },
            right: {
                loop.RESULT_FIELD: "Went right",
                loop.OUTCOME_FIELD: "Resolved",
                loop.FAILURE_FIELD: "",
            },
        }


@pytest.mark.django_db
@pytest.mark.urls(__name__)
class TestRoute:
    @pytest.fixture(autouse=True)
    def topics_on(self, _keep_service_state, settings):
        enterprise("topics", "insights")
        settings.CLOUD_DEPLOYMENT = ""
        settings.TOPICS_TAB = True

    def _get(self, client, project, topic_id):
        return client.get(
            f"/loop-under-test/{topic_id}/", {"project_id": str(project.id)}
        )

    def test_answers_what_was_made(self, auth_client, observe_project, eval_template):
        _topics.live(observe_project)
        refunds = _topics.topic(observe_project, "Refunds")
        _, live = _eval_for(observe_project, eval_template, refunds)
        made = _dataset_for(refunds)

        response = self._get(auth_client, observe_project, refunds.id)

        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert result["eval"]["id"] == str(live.id)
        assert result["dataset"]["id"] == str(made.id)
        assert (result["tests"], result["shared"]) == ([], [])

    def test_waits_for_topics_to_be_live(self, auth_client, observe_project):
        refunds = _topics.topic(observe_project, "Refunds")
        response = self._get(auth_client, observe_project, refunds.id)
        assert response.status_code == status.HTTP_409_CONFLICT, response.content

    def test_another_projects_topic_is_not_found(
        self, auth_client, observe_project, organization, user
    ):
        _topics.live(observe_project)
        elsewhere = _topics.elsewhere(organization, user)
        _topics.live(elsewhere)
        theirs = _topics.topic(elsewhere, "Refunds")
        for project in (observe_project, elsewhere):
            response = self._get(auth_client, project, theirs.id)
            assert response.status_code == status.HTTP_404_NOT_FOUND, response.content

    def test_a_viewer_reads_it(self, organization, workspace, observe_project):
        _topics.live(observe_project)
        refunds = _topics.topic(observe_project, "Refunds")
        client = _topics.viewer(organization, workspace)
        response = self._get(client, observe_project, refunds.id)
        assert response.status_code == status.HTTP_200_OK, response.content


@pytest.mark.django_db(transaction=True)
def test_two_requests_at_once_take_turns_on_the_topic(observe_project, workspace):
    """Without the lock both look for the topic's dataset before either has
    made it, and both make one."""
    refunds = _topics.topic(observe_project, "Refunds")
    both = threading.Barrier(2)

    def build():
        try:
            with transaction.atomic():
                made = _locked_topic_dataset(refunds, workspace)
                try:
                    both.wait(timeout=1)
                except threading.BrokenBarrierError:
                    pass
                if made is None:
                    _dataset_for(refunds)
        finally:
            connection.close()

    threads = [threading.Thread(target=build) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    ids = [str(refunds.id)]
    found = loop.topic_datasets(observe_project, ids, workspace=workspace)
    assert found.count() == 1


@pytest.mark.django_db
class TestBuildDataset:
    @pytest.fixture(autouse=True)
    def stored_sessions(self):
        with (
            patch(
                "tracer.views.dataset._resolve_selected_span_ids",
                return_value=["span-1", "span-2", "span-3"],
            ),
            patch("tracer.views.dataset.create_new_cells"),
        ):
            yield

    def _build(self, client, project, topic, name="Other · cases from Dec 14", **more):
        return client.post(
            NEW_DATASET,
            {
                "project": str(project.id),
                "session_ids": [str(uuid.uuid4())],
                "new_dataset_name": name,
                "mapping_config": [
                    {"col_name": "input", "span_field": "input", "data_type": "json"}
                ],
                "topic": {"topic_id": str(topic.id), **more},
            },
            format="json",
        )

    def test_keeps_the_topic_with_the_dataset(self, auth_client, observe_project):
        refunds = _topics.topic(observe_project, "Refunds")

        response = self._build(
            auth_client, observe_project, refunds, filters="Status is ERROR"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        made = Dataset.no_workspace_objects.get(
            id=response.json()["result"]["dataset_id"]
        )
        assert made.metadata[loop.TOPIC_KEY] == {
            "project_id": str(observe_project.id),
            "topic_id": str(refunds.id),
            "lens": "want",
            "name": "Refunds",
            "filters": "Status is ERROR",
            "rows": 3,
        }

    def test_marks_what_was_asked_as_its_input(self, auth_client, observe_project):
        refunds = _topics.topic(observe_project, "Refunds")
        made = self._build(auth_client, observe_project, refunds).json()["result"]

        read = auth_client.get(f"/model-hub/dataset/columns/{made['dataset_id']}/")

        [column] = read.json()["result"]["columns"]
        assert (column["name"], column["role"]) == ("input", "input")

    def test_a_second_request_is_handed_the_first(self, auth_client, observe_project):
        refunds = _topics.topic(observe_project, "Refunds")
        first = self._build(auth_client, observe_project, refunds).json()["result"]

        second = self._build(auth_client, observe_project, refunds).json()["result"]

        assert second["dataset_id"] == first["dataset_id"]
        assert second["status"] == "existing"

    def test_two_topics_of_one_name_each_have_their_own(
        self, auth_client, observe_project
    ):
        want = _topics.topic(observe_project, "Other")
        short = _topics.topic(observe_project, "Other", lens="short")

        names = [
            self._build(auth_client, observe_project, topic).json()["result"][
                "dataset_name"
            ]
            for topic in (want, short)
        ]

        assert names == ["Other · cases from Dec 14", "Other · cases from Dec 14 (2)"]

    def test_a_topic_that_is_gone_makes_nothing(self, auth_client, observe_project):
        hidden = _topics.topic(observe_project, "Refunds", status=TopicStatus.HIDDEN)
        response = self._build(auth_client, observe_project, hidden)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert not Dataset.no_workspace_objects.filter(
            name__startswith="Other · cases"
        ).exists()
