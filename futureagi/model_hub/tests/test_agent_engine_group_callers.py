"""More places that grade stored rows: composite dataset evaluations, the evaluation
of a finished experiment run and a preview that becomes a run. Their agent judges
belong to a group too."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.db import OperationalError

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from ee.agent_runtime.contracts import ENGINE_GROUP
from model_hub.models.agent_engine import AgentEngineGroup
from model_hub.models.choices import CellStatus
from model_hub.models.develop_dataset import Cell
from model_hub.models.evals_metric import CompositeEvalChild
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services import agent_engine_groups, external_run_evaluations
from model_hub.services import dataset_preview_promote_job as job
from model_hub.services.agent_engine_groups import engine_for_eval
from model_hub.services.dataset_preview_promote import PreviewPromoteEvaluationRunner
from model_hub.services.external_run_evaluations import StoredEvaluationRunner
from model_hub.tasks import composite_runner
from model_hub.tests.test_agent_engine_groups import (  # noqa: F401 -- fixtures
    AGENT,
    LLM,
    composite_of,
    dataset_eval,
    engine,
    task_eval,
    template_of,
)
from model_hub.tests.test_dataset_preview_promote_job import (  # noqa: F401 -- fixtures
    CHILDREN,
    EVALUATE,
    credits,
    dataset,
    queue,
    start,
)
from model_hub.tests.test_stored_run_evaluation_task import (  # noqa: F401 -- fixtures
    queued,
    uploaded_run,
)
from model_hub.types import CompositeChildResult
from tracer.models.observation_span import EvalEntryStatus, EvalLogger
from tracer.services.eval_tasks import run_entry


@pytest.mark.django_db
def test_the_children_of_a_composite_evaluation_are_in_its_group(
    monkeypatch,
    organization,
    workspace,
    dataset_eval,  # noqa: F811
):
    metric = dataset_eval.metric
    metric.template = composite_of(organization, workspace, AGENT)
    metric.save()
    column = dataset_eval.cell(status=CellStatus.RUNNING, value="").column
    seen = []

    def children(**_kwargs):
        seen.append(ENGINE_GROUP.get())
        raise RuntimeError("the judge broke")

    monkeypatch.setattr(composite_runner, "execute_composite_children_sync", children)
    runner = composite_runner.CompositeEvaluationRunner(metric.id)
    runner._run_single_row(dataset_eval.row, column, None)

    assert seen == [("eval_column", str(metric.id))]
    assert ENGINE_GROUP.get() is None
    assert Cell.objects.get(column=column).status == CellStatus.ERROR.value


def test_the_evaluation_of_a_finished_run_is_in_its_group():
    seen = []

    class Runner(StoredEvaluationRunner):
        def __init__(self):
            self.user_eval_metric = SimpleNamespace(config={"mapping": {}})
            self.dataset = SimpleNamespace(id="dataset")
            self._pair = {"metric_id": "metric"}

        def _process_eval_result(self, row, mappings, *, selected_row=False):
            seen.append(ENGINE_GROUP.get())
            return {}, CellStatus.ERROR.value, None

    item = SimpleNamespace(id="item", input={}, expected=None, output=None)
    assert Runner().evaluate(item) == {"metric_id": "metric", "status": "error"}
    assert seen == [("eval_column", "metric")]
    assert ENGINE_GROUP.get() is None


def test_a_preview_that_becomes_a_run_is_graded_in_the_group_of_its_evaluation():
    seen = []

    class Runner(PreviewPromoteEvaluationRunner):
        def __init__(self):
            self._promote_metric = SimpleNamespace(id="metric")
            self._promote_dataset = SimpleNamespace(id="dataset")
            self._promote_template = SimpleNamespace(choice_scores=None)
            self._promote_version = SimpleNamespace(choice_scores=None)
            self._pair = {}

        def _process_eval_result(self, row, mappings, *, selected_row=False):
            seen.append(ENGINE_GROUP.get())
            return {}, CellStatus.ERROR.value, None

    item = SimpleNamespace(id="item", input={}, expected=None, metadata={})
    assert Runner().evaluate_item(item)[0]["status"] != "assessed"
    assert seen == [("eval_column", "metric")]
    assert ENGINE_GROUP.get() is None


# --- runs that store no cells: one kind of grading from the first row to the last ------


@pytest.fixture
def judge(engine, organization):  # noqa: F811
    """Judges that say which grading they were given. The operator switches the
    organization to v2 after the third verdict."""
    state = SimpleNamespace(profiles=[], groups=set(), switch_after=3, called=0)

    def grade():
        state.called += 1
        if len(state.profiles) == state.switch_after:
            engine("python_v2")
        state.profiles.append(engine_for_eval(organization.id).profile)
        state.groups.add(ENGINE_GROUP.get())

    state.grade = grade
    return state


@pytest.fixture
def promoted(auth_client, dataset, queue, credits, judge):  # noqa: F811
    """Promotes a preview over the seven rows of the dataset and scores the run."""

    def promote(template):
        with patch(
            "model_hub.services.eval_run_admission._agents_allowed", return_value=True
        ):
            response = start(auth_client, dataset, template)
        assert response.status_code == 200, response.data
        run_id = response.data["result"]["run_id"]

        def child(*, child_template, link, weight, **_kwargs):
            judge.grade()
            return CompositeChildResult(
                child_id=str(child_template.id),
                child_name=child_template.name,
                order=link.order,
                score=1.0,
                status="completed",
                weight=weight,
            )

        def single(self, row, mappings):
            judge.grade()
            return {"reason": "ok"}, CellStatus.PASS.value, {"score": 0.5}

        with (
            patch(EVALUATE, single),
            patch(f"{CHILDREN}._execute_child", side_effect=child),
            patch(f"{CHILDREN}._log_composite_usage", return_value=None),
            patch.object(job, "WORKERS", 1),
        ):
            job.run_preview_promotion(run_id)
        return ExperimentRun.no_workspace_objects.get(id=run_id)

    return promote


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")
@pytest.mark.parametrize("kind", ["single", "composite"])
def test_a_promoted_preview_is_graded_alike_and_so_is_the_next_one(
    organization, workspace, judge, promoted, kind
):
    if kind == "composite":
        template = composite_of(organization, workspace, AGENT)
    else:
        config = {**AGENT, "rule_prompt": "{{output}}", "required_keys": ["output"]}
        template = template_of(
            organization, workspace, config, eval_type="agent", model="gpt-4o"
        )
    run = promoted(template)

    metric_id = run.evaluator_versions[0]["metric_id"]
    assert judge.profiles == ["legacy"] * 7
    assert judge.groups == {("eval_column", metric_id)}
    assert ENGINE_GROUP.get() is None

    # Every run of one evaluator has the same hidden evaluation, so that they can be
    # ranked against each other.
    again = promoted(template)
    assert again.id != run.id
    assert again.evaluator_versions[0]["metric_id"] == metric_id
    assert judge.profiles == ["legacy"] * 14
    assert AgentEngineGroup.objects.get().profile == "legacy"


@pytest.mark.integration
@pytest.mark.django_db
def test_the_evaluation_of_a_finished_run_goes_on_as_it_began(
    queued,  # noqa: F811
    judge,
    monkeypatch,
):
    """The worker ends after the first row. The next one has the new setting."""
    run_id, _payload = queued
    judge.switch_after = 1

    def graded(self, row, mappings, *, selected_row=False):
        judge.grade()
        return {"reason": "ok"}, CellStatus.PASS.value, {"score": 0.5}

    monkeypatch.setattr(StoredEvaluationRunner, "_process_eval_result", graded)
    monkeypatch.setattr(external_run_evaluations, "_continue_run", lambda *_: None)
    clock = iter([0, 0])
    with monkeypatch.context() as first:
        first.setattr(
            external_run_evaluations.time, "monotonic", lambda: next(clock, 10**9)
        )
        external_run_evaluations.process_stored_run_evaluation(run_id)
    assert judge.profiles == ["legacy"]

    external_run_evaluations.process_stored_run_evaluation(run_id)
    assert judge.profiles == ["legacy", "legacy"]


# --- a group that cannot be decided -------------------------------------------------------


@pytest.fixture
def no_history(monkeypatch, engine):  # noqa: F811
    """The organization is on v2, and the database fails while a group is decided."""
    engine("python_v2")
    broken = Mock(side_effect=OperationalError("timeout"))
    monkeypatch.setattr(agent_engine_groups, "_has_verdicts", broken)
    return broken


@pytest.mark.django_db
def test_a_composite_row_whose_group_cannot_be_decided_asks_no_child(
    monkeypatch,
    organization,
    workspace,
    no_history,
    dataset_eval,  # noqa: F811
):
    """Its other children would give the row a score without the agent's part."""
    metric = dataset_eval.metric
    metric.template = composite_of(organization, workspace, AGENT)
    llm = template_of(organization, workspace, LLM)
    CompositeEvalChild.objects.create(parent=metric.template, child=llm, order=1)
    metric.save()
    column = dataset_eval.cell(status=CellStatus.RUNNING, value="").column
    children = Mock()
    monkeypatch.setattr(composite_runner, "execute_composite_children_sync", children)

    runner = composite_runner.CompositeEvaluationRunner(metric.id)
    runner._run_single_row(dataset_eval.row, column, None)

    cell = Cell.objects.get(column=column)
    assert cell.status == CellStatus.ERROR.value and "Please retry" in cell.value
    assert not children.called and not AgentEngineGroup.objects.exists()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")
def test_a_promoted_composite_asks_once_for_each_row(
    monkeypatch,
    organization,
    workspace,
    engine,  # noqa: F811
    judge,
    promoted,
):
    """Its two judges ask again. That must not reach a database that fails by then."""
    engine("python_v2")
    template = composite_of(organization, workspace, AGENT)
    second = template_of(organization, workspace, AGENT)
    CompositeEvalChild.objects.create(parent=template, child=second, order=1)
    real, asked = agent_engine_groups.stored_group, []

    def one_question_for_each_row(*args):
        asked.append(args)
        if len(asked) > 7:
            raise OperationalError("timeout")
        return real(*args)

    monkeypatch.setattr(agent_engine_groups, "stored_group", one_question_for_each_row)
    run = promoted(template)

    assert (len(asked), judge.profiles) == (7, ["v2"] * 14)
    items = ExperimentRunItem.no_workspace_objects.filter(run=run)
    assert [item.score_refs[0]["value"] for item in items] == [1.0] * 7


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")
def test_a_promoted_composite_whose_group_cannot_be_decided_asks_no_child(
    organization, workspace, judge, promoted, no_history
):
    run = promoted(composite_of(organization, workspace, AGENT))

    assert judge.called == 0
    items = ExperimentRunItem.no_workspace_objects.filter(run=run)
    assert [item.score_refs[0]["status"] for item in items] == ["error"] * 7
    assert not AgentEngineGroup.objects.exists()


@pytest.mark.django_db
def test_a_task_entry_whose_group_cannot_be_decided_ends_with_an_error(
    monkeypatch,
    organization,
    workspace,
    no_history,
    task_eval,  # noqa: F811
):
    template = template_of(organization, workspace)
    task_eval.result(template, None, status="running", output_float=None)
    entry = EvalLogger.objects.get()
    monkeypatch.setattr(
        run_entry, "_run_for_target", lambda *_, **__: engine_for_eval(organization.id)
    )

    assert run_entry.run_entry(entry) == EvalEntryStatus.ERRORED
    entry.refresh_from_db()
    assert entry.error and "Please retry" in entry.error_message
    assert not AgentEngineGroup.objects.exists()
