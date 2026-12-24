"""The Agreement tab's judge comparison, training files and their access rules.

Rows, labels, evaluations and the scoring task are real; only the judge's answer
and the broker are replaced.
"""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import CellStatus, SourceChoices, StatusType
from model_hub.models.dataset_share import DatasetAccessRecord
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.score import Score
from model_hub.services import eval_judge_scoring as scoring
from model_hub.views.develop_dataset import run_evaluation_task
from model_hub.views.eval_runner import EvaluationRunner
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db(transaction=True)

OTHER = "gpt-4o"
QUEUE = "model_hub.tasks.judge_scoring.score_judge_rows.apply_async"
RERUN = "model_hub.views.develop_dataset.run_evaluation_task"
SHARES = {
    "train_share": 50,
    "validation_share": 0,
    "test_share": 50,
    "seed": "3",
}


@pytest.fixture
def judged(organization, workspace, user):
    """Four labelled rows, all scored by an evaluation that judges with Turing."""
    dataset = Dataset.objects.create(
        name="Support", organization=organization, workspace=workspace, user=user
    )
    question, answer = (
        Column.objects.create(
            name=name, dataset=dataset, data_type="text", source="OTHERS"
        )
        for name in ("question", "answer")
    )
    template = EvalTemplate.objects.create(
        name="grounded",
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type="llm",
        template_type="single",
        model="turing_small",
        criteria="Is {{output}} right for {{input}}?",
        choices=["Passed", "Failed"],
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "Is {{output}} right for {{input}}?",
            "required_keys": ["input", "output"],
            "output": "Pass/Fail",
            "custom_eval": True,
            "model": "turing_small",
        },
    )
    metric = UserEvalMetric.objects.create(
        name="Grounded",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=template,
        user=user,
        # What the add-evaluation request stores: the model is the binding's own.
        model="turing_large",
        config={"mapping": {"input": str(question.id), "output": str(answer.id)}},
        status=StatusType.COMPLETED.value,
    )
    score = Column.objects.create(
        name="Grounded",
        dataset=dataset,
        data_type="boolean",
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
    )
    label = AnnotationsLabels.objects.create(
        name="Correct?",
        type="categorical",
        organization=organization,
        workspace=workspace,
        settings={
            "options": [{"label": "Passed"}, {"label": "Failed"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
    )
    rows = []
    for order, (judge, human, note) in enumerate(
        [
            ("Passed", "Passed", ""),
            ("Passed", "Failed", "The link is dead."),
            ("Failed", "Failed", ""),
            ("Passed", "Passed", ""),
        ]
    ):
        row = Row.objects.create(dataset=dataset, order=order)
        rows.append(row)
        for column, value, infos in (
            (question, f"question {order}", {}),
            (answer, f"answer {order}", {}),
            (score, judge, {"reason": f"reason {order}"}),
        ):
            Cell.objects.create(
                dataset=dataset,
                row=row,
                column=column,
                value=value,
                value_infos=json.dumps(infos),
                status=CellStatus.PASS.value,
            )
        Score.objects.create(
            source_type="dataset_row",
            dataset_row=row,
            label=label,
            annotator=user,
            value={"selected": [human]},
            notes=note,
            score_source="human",
            organization=organization,
            workspace=workspace,
        )
    with (
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ) as credits,
        patch("model_hub.views.eval_agreement.own_credential", return_value="key"),
        patch(QUEUE) as queue,
    ):
        yield SimpleNamespace(
            dataset=dataset,
            template=template,
            metric=metric,
            question=question,
            answer=answer,
            label=label,
            rows=rows,
            url=f"/model-hub/eval-templates/{template.id}/agreement/",
            source=f"{metric.id}:{label.id}",
            credits=credits,
            queue=queue,
        )


def member_client(judged, email, level):
    organization, workspace = judged.dataset.organization, judged.dataset.workspace
    person = User.objects.create(email=email, organization=organization, is_active=True)
    OrganizationMembership.no_workspace_objects.create(
        user=person, organization=organization, level=level, is_active=True
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=person, workspace=workspace, level=level, is_active=True
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=person)
    client.set_workspace(workspace)
    return client


def compare(client, judged, **params):
    response = client.get(
        judged.url,
        {"source": judged.source, "compare_judge_model": OTHER, **params},
    )
    assert response.status_code == 200, response.data
    return response.data["result"]["report"]["compare"]


def score(client, judged, **body):
    return client.post(
        judged.url,
        {"source": judged.source, "compare_judge_model": OTHER, **body},
        format="json",
    )


def run_queued(judged, answers, calls=None):
    """Run the queued job as a worker does; the judge answers by row order."""

    def answered(self, row, mappings):
        value = answers[row.order]
        if calls is not None:
            calls.append(row.order)
        return {"reason": "because"}, CellStatus.PASS.value, value

    with (
        patch.object(EvaluationRunner, "_process_eval_result", answered),
        patch("model_hub.views.develop_dataset.get_mixpanel_properties"),
        patch("model_hub.views.develop_dataset.track_mixpanel_event"),
    ):
        return scoring.run_judge_scoring(*judged.queue.call_args.kwargs["args"])


class TestCompare:
    def test_reading_a_comparison_calls_no_judge_and_claims_no_cost(
        self, auth_client, judged
    ):
        report = auth_client.get(judged.url, {"source": judged.source}).data["result"][
            "report"
        ]
        # The binding's own model, not the evaluator's.
        assert report["judge_model"] == "turing_large"
        assert report["editable"] is True
        found = compare(auth_client, judged)

        assert found["coverage"] == {
            "total": 4,
            "scored": 0,
            "running": 0,
            "failed": 0,
            "missing": 4,
        }
        assert found["n"] == 0 and found["accuracy"] is None
        assert found["evaluation_name"] is None
        assert not {"judge_calls", "scored_usd"} & set(found)
        judged.queue.assert_not_called()
        assert UserEvalMetric.objects.filter(dataset=judged.dataset).count() == 1

    def test_scoring_runs_the_other_judge_on_the_labelled_rows_only(
        self, auth_client, judged, user
    ):
        unlabelled = Row.objects.create(dataset=judged.dataset, order=9)
        response = score(auth_client, judged)
        assert response.status_code == 200, response.data
        result = response.data["result"]
        assert (result["queued"], result["judge_model"]) == (4, OTHER)
        assert result["evaluation_name"] == f"Grounded ({OTHER})"

        metric = UserEvalMetric.objects.get(pk=result["binding_id"])
        assert metric.model == metric.config["run_config"]["model"] == OTHER
        assert metric.config["mapping"] == judged.metric.config["mapping"]
        # The dataset poller runs every row of a "NotStarted" evaluation.
        assert metric.status == StatusType.INACTIVE.value
        metric_id, row_ids, actor_user_id = judged.queue.call_args.kwargs["args"]
        assert metric_id == str(metric.id)
        assert set(row_ids) == {str(row.id) for row in judged.rows}
        assert str(unlabelled.id) not in row_ids
        assert actor_user_id == str(user.id)
        assert compare(auth_client, judged)["coverage"]["running"] == 4

        done = run_queued(judged, ["Passed", "Failed", "Failed", "Failed"])
        assert done == "done"
        found = compare(auth_client, judged)
        assert found["coverage"]["scored"] == found["n"] == 4
        assert found["accuracy"] == 0.75
        assert found["current"]["judge_model"] == "turing_large"
        assert found["current"]["accuracy"] == 0.75
        assert found["judge_vs_judge"]["agreement"] == 0.5
        assert set(found["judge_vs_judge"]["differ_rows"]) == {
            str(judged.rows[1].id),
            str(judged.rows[3].id),
        }
        dataset = Dataset.objects.get(pk=judged.dataset.pk)
        column = Column.objects.get(
            source_id=str(metric.id), source=SourceChoices.EVALUATION.value
        )
        assert str(column.id) in dataset.column_order

    def test_a_second_request_scores_only_what_is_missing(self, auth_client, judged):
        first = score(auth_client, judged).data["result"]
        # Two clicks: the rows are already being scored.
        again = score(auth_client, judged)
        assert again.data["result"]["queued"] == 0
        assert judged.queue.call_count == 1
        run_queued(judged, ["Passed", "Failed", "Failed", "Failed"])
        assert score(auth_client, judged).data["result"]["queued"] == 0

        failed = Cell.objects.get(
            row=judged.rows[0], column__source_id=first["binding_id"]
        )
        Cell.objects.filter(pk=failed.pk).update(status=CellStatus.ERROR.value)
        partial = compare(auth_client, judged)
        # Both judges are measured on the three rows both have a score for.
        assert partial["coverage"]["failed"] == 1
        assert partial["n"] == partial["current"]["n"] == 3
        missing = score(auth_client, judged).data["result"]
        assert missing["queued"] == 1
        assert missing["binding_id"] == first["binding_id"]

        Cell.objects.filter(pk=failed.pk).update(status=CellStatus.PASS.value)
        rescored = score(auth_client, judged, rescore=True).data["result"]
        assert rescored["queued"] == 4
        assert UserEvalMetric.objects.filter(dataset=judged.dataset).count() == 2

    def test_a_row_whose_worker_is_gone_can_be_scored_again(self, auth_client, judged):
        metric = score(auth_client, judged).data["result"]["binding_id"]
        Cell.objects.filter(column__source_id=metric).update(
            updated_at=timezone.now() - timedelta(hours=3)
        )
        assert compare(auth_client, judged)["coverage"]["failed"] == 4
        assert score(auth_client, judged).data["result"]["queued"] == 4

    def test_an_evaluation_with_other_inputs_is_not_this_judge(
        self, auth_client, judged
    ):
        UserEvalMetric.objects.create(
            name="Other inputs",
            organization=judged.dataset.organization,
            workspace=judged.dataset.workspace,
            dataset=judged.dataset,
            template=judged.template,
            model=OTHER,
            config={
                "mapping": {
                    "input": str(judged.answer.id),
                    "output": str(judged.question.id),
                }
            },
        )
        assert compare(auth_client, judged)["evaluation_name"] is None

    def test_no_credits_refuses_before_anything_is_written(self, auth_client, judged):
        judged.credits.return_value = SimpleNamespace(
            allowed=False,
            reason="AI credits are used up.",
            error_code="USAGE_LIMIT",
            dimension="ai_credits",
            current_usage=1,
            limit=1,
            upgrade_cta=None,
        )
        response = score(auth_client, judged)
        assert response.status_code == 402
        assert "AI credits are used up." in str(response.data)
        assert UserEvalMetric.objects.filter(dataset=judged.dataset).count() == 1
        judged.queue.assert_not_called()

    def test_a_task_that_cannot_start_leaves_no_row_waiting(self, auth_client, judged):
        judged.queue.side_effect = RuntimeError("no broker")
        response = score(auth_client, judged)
        assert response.status_code == 503
        assert "Nothing was charged" in str(response.data)
        assert compare(auth_client, judged)["coverage"]["failed"] == 4

    def test_a_rescore_that_cannot_start_keeps_the_scores(self, auth_client, judged):
        score(auth_client, judged)
        run_queued(judged, ["Passed", "Failed", "Failed", "Failed"])
        before = compare(auth_client, judged)
        judged.queue.side_effect = RuntimeError("no broker")
        assert score(auth_client, judged, rescore=True).status_code == 503
        after = compare(auth_client, judged)
        assert after == before
        assert after["coverage"]["scored"] == 4

    def test_a_job_tried_again_sends_no_row_twice(self, auth_client, judged):
        """The confirm names the number of judge calls."""
        score(auth_client, judged)
        answers = ["Passed", "Failed", "Failed", "Passed"]
        calls: list[int] = []

        def lost_after_one_batch(batch, run=run_evaluation_task):
            if calls:
                raise RuntimeError("worker lost")
            run(batch)

        with (
            patch.object(scoring, "BATCH_ROWS", 2),
            patch(RERUN, lost_after_one_batch),
            pytest.raises(RuntimeError),
        ):
            run_queued(judged, answers, calls)
        assert sorted(calls) == [0, 1]
        half = compare(auth_client, judged)["coverage"]
        assert (half["scored"], half["running"]) == (2, 2)

        assert run_queued(judged, answers, calls) == "done"
        assert sorted(calls) == [0, 1, 2, 3]
        assert compare(auth_client, judged)["coverage"]["scored"] == 4

    def test_a_long_job_goes_on_in_another_pass(self, auth_client, judged):
        score(auth_client, judged)
        answers = ["Passed", "Failed", "Failed", "Passed"]
        calls: list[int] = []
        with (
            patch.object(scoring, "BATCH_ROWS", 3),
            patch.object(scoring, "PASS_SECONDS", -1),
        ):
            assert run_queued(judged, answers, calls) == "continued"
            assert sorted(calls) == [0, 1, 2]
            _, left, _ = judged.queue.call_args.kwargs["args"]
            assert left == [str(judged.rows[3].id)]
            assert run_queued(judged, answers, calls) == "done"
        assert sorted(calls) == [0, 1, 2, 3]

    def test_a_run_that_scores_nothing_ends_and_leaves_no_row_waiting(
        self, auth_client, judged
    ):
        score(auth_client, judged)
        # The rerun task logs its own failure and returns.
        with patch(RERUN) as task:
            assert (
                scoring.run_judge_scoring(*judged.queue.call_args.kwargs["args"])
                == "done"
            )
        assert task.call_count == 1
        assert compare(auth_client, judged)["coverage"]["failed"] == 4

    def test_more_rows_than_one_comparison_takes_are_refused(self, auth_client, judged):
        with patch("model_hub.services.eval_judge_scoring.MAX_SCORING_ROWS", 3):
            response = score(auth_client, judged)
        assert response.status_code == 400
        assert "at most 3 rows" in str(response.data)
        judged.queue.assert_not_called()

    def test_the_same_model_and_an_evaluator_without_a_judge_are_refused(
        self, auth_client, judged
    ):
        same = score(auth_client, judged, compare_judge_model="turing_large")
        assert same.status_code == 400
        EvalTemplate.objects.filter(pk=judged.template.pk).update(
            eval_type="code",
            config={"eval_type_id": "CustomCodeEval", "code": "x", "output": "score"},
        )
        response = auth_client.get(judged.url, {"source": judged.source})
        assert response.data["result"]["report"]["judge_model"] is None
        assert score(auth_client, judged).status_code == 400

    def test_viewers_and_people_without_run_access_cannot_score(self, judged):
        viewer = member_client(judged, "viewer@example.com", Level.VIEWER)
        assert score(viewer, judged).status_code == 403
        assert compare(viewer, judged)["coverage"]["missing"] == 4

        DatasetAccessRecord.objects.create(
            dataset=judged.dataset, workspace_level="view", grants=[]
        )
        member = member_client(judged, "member@example.com", Level.MEMBER)
        refused = score(member, judged)
        assert refused.status_code == 403
        assert refused.data["missing_permission"] == "run"
        judged.queue.assert_not_called()


class TestTraining:
    def training(self, client, judged, **params):
        return client.get(
            judged.url,
            {"source": judged.source, "include": "training", **SHARES, **params},
        )

    def test_files_hold_the_inputs_the_verdict_and_why(self, auth_client, judged):
        response = self.training(auth_client, judged)
        assert response.status_code == 200, response.data
        training = response.data["result"]["training"]
        assert training["instructions"] == judged.template.criteria
        assert training["instructions_from"] == "prompt"
        by_row = {row["row_id"]: row for row in training["rows"]}
        first, second = (by_row[str(row.id)] for row in judged.rows[:2])
        assert first["user"] == "<input>question 0</input>\n<output>answer 0</output>"
        # The reply the judge is asked for, with its own reason where it agrees.
        assert json.loads(first["assistant"]) == {
            "result": "Pass",
            "explanation": "reason 0",
        }
        # Where it was wrong the reviewer's note explains, never the judge.
        assert json.loads(second["assistant"]) == {
            "result": "Fail",
            "explanation": "The link is dead.",
        }

    def test_files_hold_the_instructions_the_verdicts_were_made_with(
        self, auth_client, judged
    ):
        """The app adds an evaluation with a copy of the instructions of that day,
        and a run reads that copy."""
        version = EvalTemplateVersion.objects.create_version(
            eval_template=judged.template,
            config_snapshot=judged.template.config,
            criteria=judged.template.criteria,
            organization=judged.dataset.organization,
            workspace=judged.dataset.workspace,
        )
        copied = {"rule_prompt": judged.template.criteria}
        for own in ({}, {"config": copied}):
            UserEvalMetric.objects.filter(pk=judged.metric.pk).update(
                config={**judged.metric.config, **own}
            )
            result = self.training(auth_client, judged).data["result"]
            assert result["report"]["instructions_current"] is True
            assert result["training"]["version_number"] == version.version_number

        # An Improve save is a new version; the stored verdicts are still old.
        edited = {**judged.template.config, "rule_prompt": "Is it right?"}
        EvalTemplate.objects.filter(pk=judged.template.pk).update(
            config=edited, criteria="Is it right?"
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=judged.template,
            config_snapshot=edited,
            criteria="Is it right?",
            organization=judged.dataset.organization,
            workspace=judged.dataset.workspace,
        )
        result = self.training(auth_client, judged).data["result"]
        assert result["report"]["instructions_current"] is False
        assert result["training"]["instructions"] == copied["rule_prompt"]
        assert result["training"]["version_number"] is None

    def test_a_row_the_judge_could_not_read_is_left_out(self, auth_client, judged):
        Cell.objects.filter(row=judged.rows[0], column=judged.answer).update(
            status=CellStatus.ERROR.value
        )
        training = self.training(auth_client, judged).data["result"]["training"]
        by_row = {row["row_id"]: row["user"] for row in training["rows"]}
        assert by_row.pop(str(judged.rows[0].id)) == ""
        assert all(by_row.values())

    def test_the_export_needs_download_access(self, judged):
        DatasetAccessRecord.objects.create(
            dataset=judged.dataset, workspace_level="view", grants=[]
        )
        member = member_client(judged, "reader@example.com", Level.MEMBER)
        refused = self.training(member, judged)
        assert refused.status_code == 403
        assert refused.data["missing_permission"] == "download"
        # The report itself needs view access only.
        assert member.get(judged.url).data["result"]["report"]["n"] == 4

    def test_a_dataset_without_access_is_not_a_source(self, judged):
        DatasetAccessRecord.objects.create(
            dataset=judged.dataset, workspace_level="none", grants=[]
        )
        member = member_client(judged, "outsider@example.com", Level.MEMBER)
        assert member.get(judged.url).data["result"]["sources"] == []
        assert self.training(member, judged).status_code == 404
        assert score(member, judged).status_code == 404

    def test_a_tuned_judge_is_checked_on_the_test_rows_only(self, auth_client, judged):
        training = self.training(auth_client, judged).data["result"]["training"]
        test_rows = set(training["split"]["test"])
        assert len(test_rows) == 2
        params = {**SHARES, "split": "test"}
        assert compare(auth_client, judged, **params)["coverage"]["missing"] == 2

        response = score(auth_client, judged, **params, rescore=True)
        assert response.status_code == 200, response.data
        assert set(judged.queue.call_args.kwargs["args"][1]) == test_rows
        run_queued(judged, ["Passed", "Failed", "Failed", "Passed"])
        found = compare(auth_client, judged, **params)
        assert (found["n"], found["accuracy"]) == (2, 1.0)

    def test_a_test_row_a_train_row_repeats_can_be_left_out(self, auth_client, judged):
        Cell.objects.filter(column=judged.question).update(value="Same  Question")
        Cell.objects.filter(column=judged.answer).update(value="same answer")
        params = {**SHARES, "split": "test"}
        assert compare(auth_client, judged, **params)["coverage"]["total"] == 2
        kept = compare(auth_client, judged, **params, leave_out_leaked=True)
        assert kept["coverage"]["total"] == 0

    def test_shares_that_make_no_split_are_refused(self, auth_client, judged):
        assert (
            self.training(auth_client, judged, test_share=10).status_code
            == score(auth_client, judged, split="test").status_code
            == 400
        )


class TestAppMadeJudge:
    """The app stores a judge's instructions as its system prompt and message too."""

    def store(self, judged, **config):
        config = {
            **judged.template.config,
            "system_prompt": judged.template.criteria,
            "messages": [{"role": "system", "content": judged.template.criteria}],
            **config,
        }
        EvalTemplate.objects.filter(pk=judged.template.pk).update(config=config)
        return config

    def test_can_be_improved_unless_it_has_other_turns(self, auth_client, judged):
        config = self.store(judged)
        improvement = auth_client.get(judged.url).data["result"]["improvement"]
        assert improvement["mode"] == "improve"
        self.store(
            judged,
            messages=[*config["messages"], {"role": "user", "content": "{{input}}"}],
        )
        assert auth_client.get(judged.url).data["result"]["improvement"] is None

    def test_new_instructions_replace_every_copy_of_the_old_ones(
        self, auth_client, judged
    ):
        self.store(judged)
        draft = "Is {{output}} right for {{input}}? Require a source."
        response = auth_client.put(
            f"/model-hub/eval-templates/{judged.template.id}/update/",
            {"instructions": draft, "is_draft": True},
            format="json",
        )
        assert response.status_code == 200, response.data
        config = EvalTemplate.objects.get(pk=judged.template.pk).config
        assert config["rule_prompt"] == config["system_prompt"] == draft
        assert config["messages"] == [{"role": "system", "content": draft}]

        # A system prompt of its own is no copy, and stays.
        self.store(judged, system_prompt="You are strict.")
        auth_client.put(
            f"/model-hub/eval-templates/{judged.template.id}/update/",
            {"instructions": draft, "is_draft": True},
            format="json",
        )
        config = EvalTemplate.objects.get(pk=judged.template.pk).config
        assert config["system_prompt"] == "You are strict."
        assert config["rule_prompt"] == draft


class TestRecordsWithoutAWorkspace:
    """Records from before workspaces are shown in the organization's default
    workspace, on this tab as on the evaluator and dataset pages."""

    ALL = ("template", "dataset", "metric", "label", "scores")

    def store(self, judged, kinds, workspace=None):
        """Not by save(): the save signals would fill in the current workspace."""
        for kind in kinds:
            if kind == "scores":
                records = Score.no_workspace_objects.filter(label=judged.label)
            else:
                record = getattr(judged, kind)
                records = type(record).no_workspace_objects.filter(pk=record.pk)
            assert records.update(workspace=workspace) == (
                len(judged.rows) if kind == "scores" else 1
            )

    def second_workspace(self, judged, user):
        workspace = Workspace.no_workspace_objects.create(
            name="Second",
            organization=judged.dataset.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(workspace)
        return workspace, client

    @pytest.mark.parametrize("kinds", [*[(kind,) for kind in ALL], ALL])
    def test_are_read_in_the_default_workspace_only(
        self, auth_client, judged, user, kinds
    ):
        self.store(judged, kinds)
        params = {"dataset_id": judged.dataset.id, "label_id": judged.label.id}
        response = auth_client.get(
            judged.url,
            {"source": judged.source, "include": "training", **SHARES, **params},
        )
        assert response.status_code == 200, response.data
        result = response.data["result"]
        assert result["report"]["n"] == 4
        assert result["improvement"]["mode"] == "improve"
        assert len(result["training"]["rows"]) == 4
        assert all(row["user"] for row in result["training"]["rows"])

        Cell.objects.filter(column__source_id=str(judged.metric.id)).update(
            value='{"confidence": 0.9}'
        )
        found = auth_client.get(judged.url, {"view": "confidence"}).data["result"]
        assert found["n"] == 4

        _, second = self.second_workspace(judged, user)
        assert second.get(judged.url).status_code == 404
        assert second.get(judged.url, {"view": "confidence"}).status_code == 404

    @pytest.mark.parametrize("kinds", [("metric",), ALL])
    def test_a_comparison_is_scored_once(self, auth_client, judged, kinds):
        self.store(judged, kinds)
        first = score(auth_client, judged)
        assert first.status_code == 200, first.data
        assert first.data["result"]["queued"] == 4
        made = UserEvalMetric.no_workspace_objects.get(
            pk=first.data["result"]["binding_id"]
        )
        # The save signals gave it the caller's workspace, which its source lacks.
        assert made.workspace_id is not None
        again = score(auth_client, judged).data["result"]
        assert again["queued"] == 0
        assert again["binding_id"] == first.data["result"]["binding_id"]
        assert judged.queue.call_count == 1
        run_queued(judged, ["Passed", "Failed", "Failed", "Failed"])
        assert compare(auth_client, judged)["coverage"]["scored"] == 4
        assert (
            UserEvalMetric.no_workspace_objects.filter(dataset=judged.dataset).count()
            == 2
        )

    @pytest.mark.parametrize("kinds", [("metric",), ALL])
    def test_a_judge_is_improved_on_them(self, auth_client, judged, kinds):
        self.store(judged, kinds)
        read = []

        def scored(template, instructions, model, examples, *args, **kwargs):
            read.extend(row["inputs"]["input"] for row in examples)
            return {row["row_id"]: row["human"] for row in examples}

        service = "model_hub.services.eval_improve"
        with (
            patch(f"{service}.own_credential", return_value="key"),
            patch(f"{service}._build_judge"),
            patch(f"{service}._score", scored),
        ):
            response = auth_client.post(
                f"/model-hub/eval-templates/{judged.template.id}/improve/",
                {
                    "source_key": judged.source,
                    "draft_share": 50,
                    "seed": "3",
                    "instructions": "Is {{output}} right for {{input}}? Be strict.",
                },
                format="json",
            )
        assert response.status_code == 200, response.data
        assert set(read) == {f"question {order}" for order in range(4)}

    def test_labels_count_on_a_dataset_of_any_workspace(self, judged, user):
        """Older annotations were copied into scores without a workspace."""
        workspace, second = self.second_workspace(judged, user)
        self.store(judged, ("template", "dataset", "metric"), workspace)
        self.store(judged, ("label", "scores"))
        params = {"source": judged.source, "label_id": judged.label.id}
        response = second.get(judged.url, params)
        assert response.status_code == 200, response.data
        assert response.data["result"]["report"]["n"] == 4

        # Those of another workspace do not.
        default = judged.dataset.workspace
        for kind in ("label", "scores"):
            self.store(judged, ("label", "scores"))
            self.store(judged, (kind,), default)
            assert second.get(judged.url).data["result"]["sources"] == []

    def test_are_never_shown_to_another_organization(self, judged):
        self.store(judged, self.ALL)
        organization = Organization.objects.create(name="Other")
        workspace = Workspace.no_workspace_objects.create(
            name="Other default",
            organization=organization,
            is_default=True,
            is_active=True,
            created_by=judged.dataset.user,
        )
        outsider = member_client(
            SimpleNamespace(
                dataset=SimpleNamespace(organization=organization, workspace=workspace)
            ),
            "other-organization@example.com",
            Level.OWNER,
        )
        assert outsider.get(judged.url).status_code == 404

        # A built-in evaluator is shared, what it scored is not.
        EvalTemplate.no_workspace_objects.filter(pk=judged.template.pk).update(
            organization=None, owner="system"
        )
        response = outsider.get(judged.url)
        assert response.status_code == 200, response.data
        assert response.data["result"]["sources"] == []
        for params in (
            {"source": judged.source},
            {"dataset_id": judged.dataset.id},
            {"label_id": judged.label.id},
        ):
            assert outsider.get(judged.url, params).status_code == 404
        confidence = outsider.get(judged.url, {"view": "confidence"})
        assert confidence.data["result"]["runs"] == []
