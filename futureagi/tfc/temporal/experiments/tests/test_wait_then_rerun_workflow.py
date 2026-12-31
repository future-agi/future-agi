"""A rerun accepted during a run starts when that run has ended."""

import asyncio
import threading
import time
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from temporalio import activity, workflow
from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from tfc.temporal.experiments import activities, get_activities, get_workflows
from tfc.temporal.experiments.types import StartWaitingRerunInput, WaitThenRerunInput
from tfc.temporal.experiments.workflows import WaitThenRerunWorkflow

TASK_QUEUE = "wait-then-rerun"
# The conftest replaces it for every test here.
PROCESS_ROW = activities._process_row_sync
RERUN = WaitThenRerunInput(
    experiment_id="exp-1",
    request={"user_eval_metric_ids": ["metric-1"]},
    user_id="user-1",
)


async def _run_with(options, answer, *, cancel_after=None):
    """The workflow over a stand-in activity: its result and what it asked."""
    looks: list[StartWaitingRerunInput] = []
    looked = asyncio.Event()

    @activity.defn(name="start_waiting_rerun_activity")
    async def look(input: StartWaitingRerunInput) -> str:
        looks.append(input)
        if cancel_after is not None and len(looks) >= cancel_after:
            looked.set()
        return answer(looks)

    async with await WorkflowEnvironment.start_time_skipping(**options) as env:
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[WaitThenRerunWorkflow],
            activities=[look],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                WaitThenRerunWorkflow.run,
                RERUN,
                id="rerun-experiment-cells-exp-1-after-0123456789abcdef",
                task_queue=TASK_QUEUE,
            )
            if cancel_after is not None:
                await asyncio.wait_for(looked.wait(), timeout=30)
                await handle.cancel()
                with pytest.raises(WorkflowFailureError):
                    await asyncio.wait_for(handle.result(), timeout=30)
                return (await handle.describe()).status, looks
            return await asyncio.wait_for(handle.result(), timeout=60), looks


@pytest.mark.integration
async def test_looks_again_until_the_run_has_ended(temporal_test_server_options):
    result, looks = await _run_with(
        temporal_test_server_options,
        lambda looks: "DONE" if len(looks) == 4 else "WAIT",
    )

    assert result == "DONE"
    assert [look.take_over for look in looks] == [False] * 4
    assert looks[0].rerun == RERUN
    # One name for all looks, short enough for an execution key.
    assert len({look.execution_key for look in looks}) == 1
    assert len(looks[0].execution_key) <= 128


@pytest.mark.integration
async def test_takes_over_only_a_run_that_stays_without_a_workflow(
    temporal_test_server_options,
):
    def answer(looks):
        if looks[-1].take_over:
            return "DONE"
        return "WAIT" if len(looks) == 3 else "QUIET"

    result, looks = await _run_with(temporal_test_server_options, answer)

    assert result == "DONE"
    # The run was seen alive at the third look: two quiet minutes count anew.
    assert len(looks) > 6
    assert [look.take_over for look in looks[:-1]] == [False] * (len(looks) - 1)


@pytest.mark.integration
async def test_goes_on_waiting_in_a_new_history(temporal_test_server_options):
    result, looks = await _run_with(
        temporal_test_server_options,
        lambda looks: "DONE" if len(looks) == 302 else "WAIT",
    )

    assert result == "DONE"
    assert len({look.execution_key for look in looks}) == 2


@pytest.mark.integration
async def test_a_stop_ends_the_wait(temporal_test_server_options):
    status, _ = await _run_with(
        temporal_test_server_options, lambda _: "WAIT", cancel_after=2
    )

    assert status == WorkflowExecutionStatus.CANCELED


# ---- With the database and the real activities ----------------------------


@workflow.defn
class GoingRun:
    """Stands in for the experiment's main workflow until it is released."""

    def __init__(self) -> None:
        self.released = False

    @workflow.signal
    def release(self) -> None:
        self.released = True

    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: self.released)


@pytest.fixture
def temporal_service(workflow_environment, monkeypatch):
    """The product's own client, connected to the test service."""
    from tfc import temporal
    from tfc.temporal.common.client import reset_client

    client = workflow_environment.client
    monkeypatch.setattr(
        temporal, "TEMPORAL_HOST", client.service_client.config.target_host
    )
    monkeypatch.setattr(temporal, "TEMPORAL_NAMESPACE", client.namespace)
    reset_client()
    yield workflow_environment
    reset_client()


@pytest.fixture
def scored_experiment(
    experiment, experiment_prompt_config, organization, workspace, user
):
    """An experiment whose run is going, with an evaluation added meanwhile."""
    from model_hub.models.choices import CellStatus, SourceChoices
    from model_hub.models.develop_dataset import Cell, Column, Row
    from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric

    snapshot = experiment.snapshot_dataset
    variant = experiment_prompt_config.experiment_dataset
    output = Column.objects.create(
        dataset=snapshot,
        name="output",
        data_type="text",
        source=SourceChoices.EXPERIMENT.value,
        source_id=str(variant.id),
    )
    variant.columns.add(output)
    for row in Row.objects.filter(dataset=snapshot):
        Cell.objects.create(
            dataset=snapshot,
            row=row,
            column=output,
            value="answer",
            status=CellStatus.PASS.value,
        )
    template = EvalTemplate.no_workspace_objects.create(
        name="wait-then-rerun",
        owner="system",
        eval_type="code",
        config={
            "required_keys": ["output"],
            "output": "Pass/Fail",
            "eval_type_id": "CustomCodeEval",
            "config": {},
        },
    )
    metric = UserEvalMetric.objects.create(
        name="Added",
        organization=organization,
        workspace=workspace,
        dataset=snapshot,
        template=template,
        config={"mapping": {"output": "output"}},
        source_id=str(experiment.id),
    )
    experiment.user_eval_template_ids.add(metric)
    experiment.status = "Running"
    experiment.save(update_fields=["status"])
    return experiment, metric, user, workspace


def _scoring_activities(scored):
    """The product's activities, the two that score standing in."""
    from model_hub.models.choices import CellStatus
    from model_hub.models.develop_dataset import Cell

    def score(metric_id):
        scored.append(metric_id)
        Cell.objects.filter(column__source_id__contains=metric_id).update(
            status=CellStatus.PASS.value, value="Passed"
        )

    @activity.defn(name="process_batch_template_eval_activity")
    async def score_outputs(input: dict) -> dict:
        await sync_to_async(score, thread_sensitive=False)(input["eval_template_id"])
        return {"status": "COMPLETED"}

    @activity.defn(name="run_base_evaluation_activity")
    async def score_base(input: dict) -> dict:
        await sync_to_async(score, thread_sensitive=False)(input["eval_template_id"])
        return {"status": "COMPLETED"}

    stand_ins = [score_outputs, score_base]
    names = {
        "process_batch_template_eval_activity",
        "run_base_evaluation_activity",
    }
    return stand_ins + [
        fn
        for fn in get_activities()
        if activity._Definition.must_from_callable(fn).name not in names
    ]


def _queue(experiment, metric, user, workspace):
    from model_hub.services.experiment_waiting_rerun import queue_waiting_rerun

    return queue_waiting_rerun(
        experiment,
        {"user_eval_metric_ids": [str(metric.id)]},
        workspace=workspace,
        user=user,
        new_metric_ids=[metric.id],
    )


@sync_to_async
def _set_status(experiment, status):
    type(experiment).objects.filter(id=experiment.id).update(status=status)


@sync_to_async
def _status(experiment):
    return type(experiment).objects.get(id=experiment.id).status


async def _until(condition, timeout=60):
    deadline = time.monotonic() + timeout
    while not await condition():
        assert time.monotonic() < deadline, "not reached in time"
        await asyncio.sleep(0.5)


@pytest.mark.e2e
@pytest.mark.xdist_group("temporal_experiment_e2e")
@pytest.mark.django_db(transaction=True)
class TestAgainstTheService:
    async def test_the_run_goes_on_and_the_rerun_follows(
        self, temporal_service, scored_experiment
    ):
        experiment, metric, user, workspace = scored_experiment
        client = temporal_service.client
        scored: list[str] = []
        async with Worker(
            client,
            task_queue="tasks_l",
            workflows=[*get_workflows(), GoingRun],
            activities=_scoring_activities(scored),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            main = await client.start_workflow(
                GoingRun.run, id=f"experiment-{experiment.id}", task_queue="tasks_l"
            )
            waiting_id = await sync_to_async(_queue)(
                experiment, metric, user, workspace
            )
            # The same request again joins the one that waits.
            assert waiting_id == await sync_to_async(_queue)(
                experiment, metric, user, workspace
            )
            waiting = client.get_workflow_handle(waiting_id)
            await asyncio.sleep(8)
            assert scored == []
            assert (await main.describe()).status == WorkflowExecutionStatus.RUNNING
            assert (await waiting.describe()).status == WorkflowExecutionStatus.RUNNING

            await main.signal(GoingRun.release)
            await main.result()
            await _set_status(experiment, "Completed")
            assert await asyncio.wait_for(waiting.result(), timeout=60) == "DONE"

            async def finished():
                return bool(scored) and await _status(experiment) == "Completed"

            await _until(finished)
        assert set(scored) == {str(metric.id)}

    async def test_a_stop_ends_the_waiting_rerun_too(
        self, temporal_service, scored_experiment
    ):
        from tfc.temporal.experiments import cancel_all_experiment_workflows

        experiment, metric, user, workspace = scored_experiment
        client = temporal_service.client
        scored: list[str] = []
        async with Worker(
            client,
            task_queue="tasks_l",
            workflows=[*get_workflows(), GoingRun],
            activities=_scoring_activities(scored),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            await client.start_workflow(
                GoingRun.run, id=f"experiment-{experiment.id}", task_queue="tasks_l"
            )
            waiting_id = await sync_to_async(_queue)(
                experiment, metric, user, workspace
            )
            waiting = client.get_workflow_handle(waiting_id)

            async def searchable():
                found = client.list_workflows(f"WorkflowId = '{waiting_id}'")
                return [item.id async for item in found] == [waiting_id]

            await _until(searchable)
            await _set_status(experiment, "Cancelled")
            report = await sync_to_async(cancel_all_experiment_workflows)(
                str(experiment.id)
            )
            assert report["main_cancelled"] is True

            async def ended():
                status = (await waiting.describe()).status
                return status != WorkflowExecutionStatus.RUNNING

            await _until(ended)
            await asyncio.sleep(2)
        assert scored == []
        assert await _status(experiment) == "Cancelled"

    async def test_a_waiting_rerun_the_stop_missed_starts_nothing(
        self, temporal_service, scored_experiment
    ):
        experiment, metric, user, workspace = scored_experiment
        client = temporal_service.client
        scored: list[str] = []
        async with Worker(
            client,
            task_queue="tasks_l",
            workflows=[*get_workflows(), GoingRun],
            activities=_scoring_activities(scored),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            await client.start_workflow(
                GoingRun.run, id=f"experiment-{experiment.id}", task_queue="tasks_l"
            )
            waiting_id = await sync_to_async(_queue)(
                experiment, metric, user, workspace
            )
            await _set_status(experiment, "Cancelled")
            waiting = client.get_workflow_handle(waiting_id)
            assert await asyncio.wait_for(waiting.result(), timeout=60) == "DONE"
        assert scored == []


@pytest.fixture
def openai_key(organization, workspace):
    from model_hub.models.api_key import ApiKey

    return ApiKey.objects.create(
        organization=organization,
        workspace=workspace,
        provider="openai",
        key="synthetic-second-column-key",
    )


@pytest.fixture
def versioned_template(db):
    from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

    template = EvalTemplate.no_workspace_objects.create(
        name="second-column",
        owner="system",
        eval_type="code",
        config={
            "required_keys": ["text"],
            "output": "Pass/Fail",
            "eval_type_id": "CustomCodeEval",
            "config": {},
            "code": "def evaluate(**kwargs):\n    return True",
        },
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=template, criteria="has text"
    )
    return template


@pytest.mark.e2e
@pytest.mark.xdist_group("temporal_experiment_e2e")
@pytest.mark.django_db(transaction=True)
async def test_a_second_column_of_a_new_experiment_runs_after_the_first_run(
    temporal_service,
    source_dataset,
    prompt_template,
    prompt_version,
    versioned_template,
    openai_key,
    user,
    workspace,
):
    """Created; a column rerun and an evaluation added during its first run; all
    finished: through the API."""
    from conftest import WorkspaceAwareAPIClient
    from model_hub.models.develop_dataset import Cell
    from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
    from model_hub.models.native_experiment_runs import NativeRunBinding

    release = threading.Event()
    sent: list[str] = []

    def answer(self, *args, **kwargs):
        sent.append(self.model)
        assert release.wait(60)
        return "answer", {"metadata": {"usage": {}, "cost": {}}}

    @sync_to_async
    def call(method, path, body=None):
        api_client = WorkspaceAwareAPIClient()
        api_client.force_authenticate(user=user)
        api_client.set_workspace(workspace)
        try:
            response = getattr(api_client, method)(
                f"/model-hub/experiments/{path}", body, format="json"
            )
        finally:
            api_client.stop_workspace_injection()
        assert response.status_code == 200, response.data
        return response.data["result"]

    def post(path, body):
        return call("post", path, body)

    @sync_to_async
    def runs(experiment_id):
        return {
            name: list(
                NativeRunBinding.objects.filter(
                    snapshot__experiment_id=experiment_id, variant__name=name
                ).values_list("run__status", flat=True)
            )
            for name in ExperimentDatasetTable.objects.filter(
                experiment_id=experiment_id
            ).values_list("name", flat=True)
        }

    entry = {
        "prompt_id": str(prompt_template.id),
        "prompt_version": str(prompt_version.id),
    }
    client = temporal_service.client
    with (
        patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.RunPrompt.litellm_response",
            answer,
        ),
        patch("tfc.temporal.experiments.activities._process_row_sync", PROCESS_ROW),
    ):
        async with Worker(
            client,
            task_queue="tasks_l",
            workflows=get_workflows(),
            activities=get_activities(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            created = await post(
                "v2/",
                {
                    "name": "Second column",
                    "dataset_id": str(source_dataset.id),
                    "experiment_type": "llm",
                    "prompt_config": [
                        {**entry, "name": "A", "model": "gpt-4o-mini"},
                        {**entry, "name": "B", "model": "gpt-4o"},
                    ],
                    "user_eval_metrics": [
                        {
                            "name": "Has text",
                            "template_id": str(versioned_template.id),
                            "config": {"mapping": {"text": "output"}},
                        }
                    ],
                },
            )
            experiment_id = created["experiment_id"]

            async def going():
                return bool(sent)

            await _until(going)
            names = sorted(await runs(experiment_id))
            variant = await sync_to_async(
                lambda: str(
                    ExperimentDatasetTable.objects.get(
                        experiment_id=experiment_id, name=names[1]
                    ).id
                )
            )()
            accepted = await post(
                f"v2/{experiment_id}/rerun-cells/", {"source_ids": [variant]}
            )
            assert "-after-" in accepted["workflow_id"]
            added = await post(
                f"{experiment_id}/add-eval/",
                {
                    "name": "Added",
                    "template_id": str(versioned_template.id),
                    "run": True,
                    "config": {"mapping": {"text": "output"}},
                },
            )
            # What the experiment holds and what someone who polls it reads.
            seen: list[tuple[str, str]] = []

            async def poll():
                while True:
                    stored = await sync_to_async(
                        ExperimentsTable.objects.values_list("status", flat=True).get
                    )(id=experiment_id)
                    shown = (await call("get", f"v2/{experiment_id}/"))["status"]
                    if not seen or seen[-1] != (stored, shown):
                        seen.append((stored, shown))
                    await asyncio.sleep(0.25)

            # Long enough for the waiting reruns to look less often.
            await asyncio.sleep(15)
            polling = asyncio.create_task(poll())
            release.set()

            async def all_ended():
                states = await runs(experiment_id)
                ended = {"completed", "failed"}
                return len(states[names[1]]) == 3 and all(
                    ended.issuperset(statuses) for statuses in states.values()
                )

            # One after the other, whichever looks first.
            await _until(all_ended, timeout=150)
            # Each column is also scored once more, by the added evaluation.
            assert len((await runs(experiment_id))[names[0]]) == 2

            async def settled():
                return bool(seen) and seen[-1][1] not in ("Queued", "Running")

            await _until(settled)
            polling.cancel()
    # The first end that is shown is the end of everything that was accepted.
    shown = [status for _, status in seen]
    assert set(shown[shown.index("Completed") :]) == {"Completed"}, seen
    # Three rows: one run of the first column, two of the second.
    assert len(sent) == 9
    scores = await sync_to_async(list)(
        Cell.objects.filter(
            column__source_id__endswith=f"-sourceid-{added['eval_id']}",
            column__source="experiment_evaluation",
        ).values_list("status", flat=True)
    )
    assert len(scores) == 6
    assert "running" not in scores
