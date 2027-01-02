"""An input that nobody sent, for which the criteria say themselves what happens.

``{% if context %}...{% endif %}`` is how the editor tells people to write criteria that
also work without an input. Every way in gives such an evaluation a verdict. A plain
``{{ output }}`` that nobody sent still gets none where a gate would turn green.
"""

import json
import uuid

import pytest

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from ee.agent_runtime.tests.fake_engine import installed
from ee.falcon_ai.llm_client import FalconLLMClient
from ee.turing.client import TuringClient
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    UserEvalMetric,
)
from model_hub.models.evaluation import Evaluation, StatusChoices
from sdk.tests.test_evaluations import (  # noqa: F401 -- fixture
    standalone_billing_unavailable,
)
from sdk.utils.evaluations import _run_eval
from tfc.temporal.evaluations import activities
from tracer.services.eval_tasks.run_entry import run_entry
from tracer.tests.test_eval_task_spend_limit import (  # noqa: F401 -- fixtures
    _entry,
    allow_usage,
    cost_log,
    fee,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.usefixtures(
        "standalone_billing_unavailable", "fee", "allow_usage", "cost_log"
    ),
]

ASKS = (
    "{% if context %}Context: {{ context }} {% endif %}Answer: {{ output }} "
    "Pass if it is polite{% if context %} and follows from the context{% endif %}."
)
DEFAULT = (
    "Tone: {{ context | default('friendly', true) }}. Answer: {{ output }} "
    "Pass if it is polite."
)
TOLD = {
    ASKS: "Answer: Gladly! Pass if it is polite.",
    DEFAULT: "Tone: friendly. Answer: Gladly! Pass if it is polite.",
}
JUDGES = [
    pytest.param("CustomPromptEvaluator", "python", id="llm"),
    pytest.param("AgentEvaluator", "python_v2", id="agent-v2"),
    pytest.param("AgentEvaluator", "omega", id="agent-omega"),
]
every_judge = pytest.mark.parametrize(("judge", "engine"), JUDGES, indirect=["engine"])
both_forms = pytest.mark.parametrize("criteria", [ASKS, DEFAULT], ids=["if", "default"])


@pytest.fixture
def engine(request, settings):
    settings.AGENT_ENGINE_ORGS = ""
    settings.AGENT_ENGINE_EVAL = request.param
    with installed():
        yield request.param


@pytest.fixture(autouse=True)
def requests(monkeypatch):
    """Every request that a judge's model was sent. It always passes."""
    from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator import evaluator

    sent = []
    reply = '{"explanation": "Polite.", "result": "Pass"}'

    async def upstream(client, messages, tools=None, *, tool_choice=None):
        sent.append(json.dumps(messages))
        yield {"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]}
        yield {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}

    def call(self, *args, **kwargs):
        sent.append(json.dumps(kwargs.get("prompt") or kwargs.get("messages")))
        return reply

    monkeypatch.setattr(FalconLLMClient, "stream_completion", upstream)
    monkeypatch.setattr(TuringClient, "chat_completion", call)
    monkeypatch.setattr(evaluator.CustomPromptEvaluator, "call_llm", call)
    monkeypatch.setattr(
        evaluator.CustomPromptEvaluator, "_init_client", lambda *args: None
    )
    return sent


def configured(judge, criteria):
    return {
        "eval_type_id": judge,
        "custom_eval": True,
        "output": "Pass/Fail",
        "template_format": "jinja",
        "rule_prompt": criteria,
        "required_keys": ["context", "output"],
        "model": "turing_large",
    }


@pytest.fixture
def saved(organization, workspace):
    def make(judge, criteria, **fields):
        return EvalTemplate.objects.create(
            **{
                "name": f"polite-{uuid.uuid4().hex[:8]}",
                "organization": organization,
                "workspace": workspace,
                "owner": "user",
                "eval_type": "agent" if judge == "AgentEvaluator" else "llm",
                "model": "turing_large",
                "config": configured(judge, criteria),
                **fields,
            }
        )

    return make


@every_judge
@both_forms
def test_the_sdk(judge, engine, criteria, saved, requests, user, workspace):
    template = saved(judge, criteria)

    result = _run_eval(template, {"output": "Gladly!"}, "turing_large", user, workspace)

    assert result["value"] == "Passed"
    assert len(requests) == 1 and TOLD[criteria] in requests[0]


@pytest.fixture
def gate_run(monkeypatch, user, organization, workspace):
    """What the CI route and an asynchronous SDK call run."""
    monkeypatch.setattr(activities, "close_old_connections", lambda: None)

    def run(template):
        row = Evaluation.objects.create(
            user=user,
            organization=organization,
            workspace=workspace,
            eval_template=template,
            model_name="turing_large",
            input_data={"output": "Gladly!"},
            eval_config={},
            status=StatusChoices.PENDING,
        )
        activities._run_single_evaluation_sync(str(row.id))
        row.refresh_from_db()
        return row

    return run


@every_judge
@both_forms
def test_a_gate(judge, engine, criteria, saved, gate_run, requests):
    row = gate_run(saved(judge, criteria))

    assert (row.status, row.error_message) == (StatusChoices.COMPLETED, None)
    assert TOLD[criteria] in requests[0]


@pytest.fixture
def task_run(observation_span, custom_eval_config, eval_task):
    def run(judge, criteria, **mapping):
        template = custom_eval_config.eval_template
        template.name = f"polite-{uuid.uuid4().hex[:8]}"
        template.owner = "user"
        template.eval_type = "agent" if judge == "AgentEvaluator" else "llm"
        template.config = configured(judge, criteria)
        template.save()
        custom_eval_config.mapping = mapping
        custom_eval_config.model = "turing_large"
        custom_eval_config.save()
        entry = _entry(eval_task, observation_span, custom_eval_config)
        run_entry(entry)
        entry.refresh_from_db()
        return entry

    return run


@every_judge
@both_forms
@pytest.mark.parametrize("cleared", [{}, {"context": ""}], ids=["absent", "cleared"])
def test_an_eval_task(judge, engine, criteria, cleared, task_run, requests):
    entry = task_run(judge, criteria, output="input", **cleared)

    assert (entry.error, entry.output_bool) == (False, True), entry.error_message
    assert len(requests) == 1 and "Context: " not in requests[0]


@every_judge
@both_forms
def test_the_playground(
    judge, engine, criteria, saved, requests, organization, workspace
):
    from model_hub.views.utils.evals import run_eval_func

    run_eval_func(
        {},
        {"output": "Gladly!"},
        saved(judge, criteria),
        organization,
        model="turing_large",
        source="eval_playground",
        workspace=workspace,
    )

    assert len(requests) == 1 and TOLD[criteria] in requests[0]


NO_REFERENCE = "Is {{ output }} right? It must follow from: {{ context }}."
AND_TODAYS_AGENT = pytest.mark.parametrize(
    ("judge", "engine"),
    [*JUDGES, pytest.param("AgentEvaluator", "python", id="agent-python")],
    indirect=["engine"],
)


@pytest.fixture
def play(organization, workspace):
    """A run of the evaluator page."""
    from model_hub.views.utils.evals import run_eval_func

    def run(template, mapping, **more):
        return run_eval_func(
            {},
            mapping,
            template,
            organization,
            model="turing_large",
            source="eval_playground",
            workspace=workspace,
            **more,
        )

    return run


@AND_TODAYS_AGENT
def test_the_playground_names_an_input_that_nobody_mapped(
    judge, engine, saved, requests, play
):
    """ "Does it follow from the context?" got a Pass without a context, where the SDK
    and a CI gate refuse the same call."""
    template = saved(judge, NO_REFERENCE)

    with pytest.raises(Exception, match="for eval: context."):
        play(template, {"output": "Gladly!"})
    assert requests == []

    # Sent empty, or mapped to a field that this row does not have: as before.
    play(template, {"output": "Gladly!", "context": ""})
    play(template, {"output": "Gladly!"}, mapped_keys=["output", "context"])
    assert len(requests) == 2


@AND_TODAYS_AGENT
@both_forms
def test_the_playground_still_takes_criteria_that_handle_it(
    judge, engine, criteria, saved, requests, play
):
    play(saved(judge, criteria), {"output": "Gladly!"})

    assert len(requests) == 1


def test_a_row_that_was_sent_still_stands_for_what_is_not_mapped(
    saved, requests, play, settings
):
    settings.AGENT_ENGINE_ORGS, settings.AGENT_ENGINE_EVAL = "", "python"
    template = saved("AgentEvaluator", NO_REFERENCE)
    template.config["data_injection"] = {"full_row": True}
    template.save()

    with installed():
        play(template, {"output": "Gladly!"}, row_context={"page": "Opening hours"})

    assert len(requests) == 1 and "Opening hours" in requests[0]


# It closes its connection, which ends a transaction around the test.
@pytest.mark.django_db(transaction=True)
def test_a_run_that_is_repeated_after_feedback_is_not_refused(
    saved, requests, organization, workspace
):
    from model_hub.views.utils.evals import run_eval_func_task

    template = saved("CustomPromptEvaluator", NO_REFERENCE)

    run_eval_func_task(
        {"output": "Gladly!"},
        str(template.id),
        str(organization.id),
        model="turing_large",
        workspace_id=str(workspace.id),
    )

    assert len(requests) == 1


def test_what_the_pages_say_of_their_mapping():
    from types import SimpleNamespace

    from model_hub.views.separate_evals import _keys_mapped_on_the_page as mapped

    template = SimpleNamespace(config={"required_keys": ["context", "output"]})
    paths = {"context": "metadata.page"}

    assert mapped(paths, [template], sends_no_paths=False) == ["context"]
    assert mapped({}, [template], sends_no_paths=True) == ["context", "output"]
    assert mapped(None, [template], sends_no_paths=False) == []


def test_a_composite_says_which_input_a_child_lacks(
    saved, requests, organization, workspace, settings
):
    from model_hub.utils.composite_execution import execute_composite_children_sync

    parent = saved("CustomPromptEvaluator", "", template_type="composite", config={})
    child = CompositeEvalChild.objects.create(
        parent=parent, child=saved("CustomPromptEvaluator", NO_REFERENCE), order=0
    )
    run = {
        "parent": parent,
        "child_links": [child],
        "mapping": {"output": "Gladly!"},
        "config": {},
        "org": organization,
        "workspace": workspace,
        "model": "turing_large",
    }

    (bare,) = execute_composite_children_sync(**run).child_results
    (mapped,) = execute_composite_children_sync(
        **run, mapped_keys=["context"]
    ).child_results

    assert bare.status == "failed" and "for eval: context." in bare.error
    assert mapped.status == "completed" and len(requests) == 1


@every_judge
@both_forms
def test_a_composite(judge, engine, criteria, saved, requests, organization, workspace):
    from model_hub.utils.composite_execution import execute_composite_children_sync

    parent = saved(judge, criteria, template_type="composite", config={})
    child = CompositeEvalChild.objects.create(
        parent=parent, child=saved(judge, criteria), order=0
    )

    outcome = execute_composite_children_sync(
        parent=parent,
        child_links=[child],
        mapping={"output": "Gladly!"},
        config={},
        org=organization,
        workspace=workspace,
        model="turing_large",
    )

    (result,) = outcome.child_results
    assert (result.status, result.error) == ("completed", None)
    assert TOLD[criteria] in requests[0]


@pytest.fixture
def graded(user, organization, workspace, monkeypatch):
    """The cell of an evaluation on one dataset row with these columns."""
    from model_hub.views.eval_runner import EvaluationRunner

    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)

    def grade(template, cells, mapping):
        dataset = Dataset.objects.create(
            name="answers", organization=organization, workspace=workspace, user=user
        )
        row = Row.objects.create(dataset=dataset, order=1)
        ids = {}
        for name, value in cells.items():
            column = Column.objects.create(
                name=name,
                dataset=dataset,
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.OTHERS.value,
            )
            if value is not None:
                Cell.objects.create(
                    dataset=dataset, row=row, column=column, value=value, status="pass"
                )
            ids[name] = str(column.id)
        metric = UserEvalMetric.objects.create(
            name="polite",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=template,
            user=user,
            model="turing_large",
            config={"mapping": mapping(ids)},
        )
        verdicts = Column.objects.create(
            name="polite",
            dataset=dataset,
            data_type=DataTypeChoices.BOOLEAN.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        EvaluationRunner(
            user_eval_metric_id=metric.id, column=verdicts, is_only_eval=True
        ).run_evaluation_for_row(row.id)
        return Cell.objects.get(dataset=dataset, row=row, column=verdicts)

    return grade


# The runner closes its connection, which ends a transaction around the test.
@pytest.mark.django_db(transaction=True)
@AND_TODAYS_AGENT
@pytest.mark.parametrize(
    ("context", "judged"),
    [
        (lambda ids: {}, False),
        (lambda ids: {"context": str(uuid.uuid4())}, False),
        (lambda ids: {"context": ids["page"]}, True),
        (lambda ids: {"context": ids["no cell"]}, True),
    ],
    ids=["not mapped", "column gone", "empty cell", "no cell"],
)
def test_a_dataset_names_an_input_that_has_no_column(
    judge, engine, context, judged, saved, requests, graded
):
    cell = graded(
        saved(judge, NO_REFERENCE),
        {"answer": "Gladly!", "page": "", "no cell": None},
        lambda ids: {"output": ids["answer"], **context(ids)},
    )

    if judged:
        assert (cell.status, cell.value) == ("pass", "Passed"), cell.value_infos
    else:
        assert cell.status == "error" and requests == []
        assert "for eval: context." in json.dumps([cell.value, cell.value_infos])


@pytest.fixture
def one_row(user, organization, workspace):
    """A dataset with an answer, an empty page, and a column without a cell."""
    dataset = Dataset.objects.create(
        name="answers", organization=organization, workspace=workspace, user=user
    )
    row = Row.objects.create(dataset=dataset, order=1)
    ids = {}
    for name, value in {"answer": "Gladly!", "page": "", "no cell": None}.items():
        column = Column.objects.create(
            name=name,
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        if value is not None:
            Cell.objects.create(
                dataset=dataset, row=row, column=column, value=value, status="pass"
            )
        ids[name] = str(column.id)
    return dataset, row, ids


CONTEXTS = pytest.mark.parametrize(
    ("context", "judged"), [("page", True), ("no cell", True), (None, False)]
)


@pytest.mark.django_db(transaction=True)
@AND_TODAYS_AGENT
@CONTEXTS
def test_the_test_of_a_dataset_row_says_what_its_run_says(
    judge,
    engine,
    context,
    judged,
    saved,
    requests,
    one_row,
    user,
    organization,
    workspace,
    monkeypatch,
):
    """ "Test" refused a mapped column without a cell in this row. The run judged it."""
    from evaluations.engine.registry import get_eval_class
    from model_hub.views.eval_runner import EvaluationRunner
    from model_hub.views.utils.evals import process_eval_for_single_row

    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)
    dataset, row, ids = one_row
    template = saved(judge, NO_REFERENCE)
    runner = EvaluationRunner(
        judge,
        is_only_eval=True,
        format_output=True,
        futureagi_eval=False,
        source="dataset_evaluation",
        source_id=str(template.id),
        organization_id=organization.id,
        workspace_id=workspace.id,
    )
    runner.eval_template = template
    mapping = {"output": ids["answer"]} | ({"context": ids[context]} if context else {})

    def preview():
        return process_eval_for_single_row(
            runner,
            user,
            row,
            mapping,
            {},
            False,
            get_eval_class(judge),
            template,
            False,
            "x",
            dataset.id,
            "turing_large",
            {"mapping": {}, "config": {}},
            organization=organization,
        )

    said = preview()

    assert len(requests) == judged
    assert ("for eval: context." in json.dumps(said, default=str)) is not judged


@pytest.mark.django_db(transaction=True)
@CONTEXTS
def test_a_composite_on_a_dataset_says_the_same_as_one_evaluator(
    context, judged, saved, requests, one_row, user, organization, workspace
):
    from model_hub.tasks.composite_runner import CompositeEvaluationRunner

    dataset, row, ids = one_row
    judge = "CustomPromptEvaluator"
    parent = saved(judge, "", template_type="composite", config={})
    CompositeEvalChild.objects.create(
        parent=parent, child=saved(judge, NO_REFERENCE), order=0
    )
    metric = UserEvalMetric.objects.create(
        name="polite",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=parent,
        user=user,
        model="turing_large",
        config={
            "mapping": {"output": ids["answer"]}
            | ({"context": ids[context]} if context else {})
        },
    )
    runner = CompositeEvaluationRunner(user_eval_metric_id=metric.id)
    runner._load()
    stored = []
    runner._write_cell = lambda column, row, outcome: stored.append(outcome)
    runner._write_evaluation_rows = lambda row, outcome: None

    runner._run_single_row(row, Column.objects.get(id=ids["page"]), None)

    ((child,),) = [outcome.child_results for outcome in stored]
    assert child.status == ("completed" if judged else "failed")
    assert len(requests) == judged


@pytest.fixture
def evaluated(one_row, saved, user, organization, workspace, monkeypatch):
    """What the three ways to evaluate a dataset row say of one mapping."""
    from evaluations.engine.registry import get_eval_class
    from model_hub.tasks.composite_runner import CompositeEvaluationRunner
    from model_hub.views.eval_runner import EvaluationRunner
    from model_hub.views.utils.evals import process_eval_for_single_row

    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)
    dataset, row, ids = one_row
    judge = "CustomPromptEvaluator"

    def metric(template, mapping):
        return UserEvalMetric.objects.create(
            name="polite",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=template,
            user=user,
            model="turing_large",
            config={"mapping": mapping},
        )

    def verdicts(source_id):
        return Column.objects.create(
            name="polite",
            dataset=dataset,
            data_type=DataTypeChoices.BOOLEAN.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(source_id),
        )

    def preview(template, mapping):
        judge = template.config["eval_type_id"]
        runner = EvaluationRunner(
            judge,
            is_only_eval=True,
            format_output=True,
            futureagi_eval=False,
            source="dataset_evaluation",
            source_id=str(template.id),
            organization_id=organization.id,
            workspace_id=workspace.id,
        )
        runner.eval_template = template
        return process_eval_for_single_row(
            runner,
            user,
            row,
            mapping,
            {},
            False,
            get_eval_class(judge),
            template,
            False,
            "x",
            dataset.id,
            "turing_large",
            {"mapping": {}, "config": {}},
            organization=organization,
        )

    def run(template, mapping):
        saved_metric = metric(template, mapping)
        column = verdicts(saved_metric.id)
        EvaluationRunner(
            user_eval_metric_id=saved_metric.id, column=column, is_only_eval=True
        ).run_evaluation_for_row(row.id)
        cell = Cell.objects.get(dataset=dataset, row=row, column=column)
        return [cell.value, cell.value_infos]

    def composite(template, mapping):
        parent = saved(judge, "", template_type="composite", config={})
        CompositeEvalChild.objects.create(parent=parent, child=template, order=0)
        saved_metric = metric(parent, mapping)
        column = verdicts(saved_metric.id)
        # As a run leaves it before it begins.
        Cell.objects.create(dataset=dataset, row=row, column=column, status="running")
        runner = CompositeEvaluationRunner(user_eval_metric_id=saved_metric.id)
        runner._load()
        runner._run_single_row(row, column, None)
        cell = Cell.objects.get(dataset=dataset, row=row, column=column)
        return [cell.value, cell.value_infos]

    return {"preview": preview, "run": run, "composite": composite}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("way", ["preview", "run", "composite"])
@pytest.mark.parametrize(
    ("status", "judged"),
    [("pass", True), ("error", False), ("running", False), (None, False)],
)
def test_a_prompt_without_an_answer_is_no_empty_input(
    way, status, judged, saved, requests, one_row, evaluated
):
    """A prompt that failed or still ran was refused. One that had never run for the
    row had no cell, counted as an empty input, and was judged."""
    dataset, row, ids = one_row
    column = Column.objects.create(
        name="prompt",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
    )
    if status:
        Cell.objects.create(
            dataset=dataset, row=row, column=column, value="Hours", status=status
        )
    mapping = {"output": ids["answer"], "context": str(column.id)}

    said = evaluated[way](saved("CustomPromptEvaluator", NO_REFERENCE), mapping)

    assert len(requests) == judged
    refusal = "A prompt input failed or has not finished."
    assert (refusal in json.dumps(said, default=str)) is not judged


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("way", ["preview", "run", "composite"])
@pytest.mark.parametrize("status", ["error", "running", None])
@pytest.mark.parametrize(
    ("criteria", "keys", "judged"),
    [
        ("Is {{ output }} right?", ["output"], True),
        ("Is {{ output }} right? It is a row of prompts.", ["output"], True),
        ("Is the prompt polite?", [], False),
        ("Is {{ output }} the same as {{ row.prompt }}?", ["output"], True),
    ],
    ids=["mapped", "word", "nothing mapped", "field of the row"],
)
def test_another_prompt_of_the_row_that_failed_refuses_only_what_rests_on_it(
    way, status, criteria, keys, judged, saved, requests, one_row, evaluated
):
    """With the whole row switched on, one failed prompt among its columns refused the
    evaluation of an answer that was there."""
    dataset, row, ids = one_row
    column = Column.objects.create(
        name="prompt",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
    )
    if status:
        Cell.objects.create(
            dataset=dataset, row=row, column=column, value="PROVIDER_503", status=status
        )
    template = saved("AgentEvaluator", criteria)
    template.config |= {"data_injection": {"full_row": True}, "required_keys": keys}
    template.save()

    said = evaluated[way](template, {"output": ids["answer"]} if keys else {})

    assert len(requests) == judged
    refusal = "A prompt input failed or has not finished."
    assert (refusal in json.dumps(said, default=str)) is not judged
    if judged:
        assert "(no answer: this prompt failed or has not finished)" in requests[0]
        assert "PROVIDER_503" not in requests[0]
        if "row.prompt" in criteria:
            assert "the same as (no answer: this prompt failed" in requests[0]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("switch", [True, False])
@pytest.mark.parametrize(
    ("criteria", "keys", "shown"),
    [
        ("Is the answer polite?", [], "**answer:** Gladly!"),
        (
            "Is {{ output }} the same as {{ row.answer }}?",
            ["output"],
            "the same as Gladly!?",
        ),
    ],
)
def test_a_child_of_a_composite_gets_the_row_that_it_reads(
    switch, criteria, keys, shown, saved, requests, one_row, evaluated
):
    """ "Is the answer polite?" got no answer in a composite, and passed."""
    _, _, ids = one_row
    template = saved("AgentEvaluator", criteria)
    template.config |= {"data_injection": {"full_row": switch}, "required_keys": keys}
    template.save()

    evaluated["composite"](template, {"output": ids["answer"]})
    evaluated["run"](template, {"output": ids["answer"]})

    in_composite, alone = requests
    assert (shown in in_composite) is switch
    assert (shown in alone) is switch


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("way", ["preview", "run", "composite"])
def test_a_whole_row_stands_for_an_input_that_nobody_mapped(
    way, saved, requests, one_row, evaluated
):
    """The two checks of a dataset row agree: the row is sent in the preview too, and
    then a missing mapping refuses in neither."""
    _, _, ids = one_row
    template = saved("AgentEvaluator", NO_REFERENCE)
    template.config["data_injection"] = {"full_row": True}
    template.save()

    evaluated[way](template, {"output": ids["answer"]})

    assert len(requests) == 1


@pytest.mark.django_db(transaction=True)
def test_a_repeated_run_does_not_judge_without_the_row_it_had(
    saved, requests, organization, workspace
):
    """A row stood for the context in the first run. The repeated one has no row."""
    from model_hub.views.utils.evals import _keys_of_an_accepted_run, run_eval_func_task

    template = saved("AgentEvaluator", NO_REFERENCE)
    template.config["data_injection"] = {"full_row": True}
    template.save()

    run_eval_func_task(
        {"output": "Gladly!"},
        str(template.id),
        str(organization.id),
        model="turing_large",
        workspace_id=str(workspace.id),
    )

    assert requests == []
    keys = {"required_keys": ["context"]}
    for rule in ("Is {{ row.a }} ok?", "{% if trace %}x{% endif %}"):
        assert _keys_of_an_accepted_run({**keys, "rule_prompt": rule}) == []
    told = {**keys, "rule_prompt": "Is {{ context }} in a row?"}
    assert _keys_of_an_accepted_run(told) == ["context"]


def test_the_workbench_does_not_judge_a_variable_that_is_gone():
    from model_hub.utils.eval_input_validation import was_given
    from model_hub.views.prompt_template import PromptTemplateViewSet

    chat = [
        {"role": "user", "content": "Write on {{topic}} for {{ reader }}"},
        {"role": "assistant", "content": "{{old}} is a name in the answer."},
    ]
    mapping = {"a": "topic", "b": "reader", "c": "old", "d": "", "e": "output_prompt"}

    params = PromptTemplateViewSet._setup_eval_params(
        None, chat, mapping, {"topic": None}
    )

    assert [key for key in mapping if was_given(params, key)] == ["a", "b", "e"]
    # An evaluator in code reads what it always read.
    assert params == {**params, "b": "", "c": "", "d": ""}


@pytest.mark.django_db(transaction=True)
@every_judge
@both_forms
def test_a_dataset(judge, engine, criteria, saved, requests, graded):
    cell = graded(
        saved(judge, criteria),
        {"answer": "Gladly!"},
        lambda ids: {"output": ids["answer"]},
    )

    assert (cell.status, cell.value) == ("pass", "Passed"), cell.value_infos
    assert TOLD[criteria] in requests[0]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("judge", "engine"),
    [*JUDGES, pytest.param("AgentEvaluator", "python", id="agent-python")],
    indirect=["engine"],
)
def test_one_variable_can_have_two_columns(judge, engine, saved, requests, graded):
    """The two ids were read as one, and every row failed."""
    cell = graded(
        saved(judge, "Context: {{ context }}. Is {{ output }} polite?"),
        {"answer": "Gladly!", "page": "Opening hours", "faq": "Refunds"},
        lambda ids: {"output": ids["answer"], "context": [ids["page"], ids["faq"]]},
    )

    assert (cell.status, cell.value) == ("pass", "Passed"), cell.value_infos
    assert "Opening hours" in requests[0] and "Refunds" in requests[0]


@every_judge
@pytest.mark.parametrize(
    "criteria",
    [
        "{% if context %}{{ context }} ({{ source }}). {% endif %}Answer: {{ output }}",
        "{% set has = context is defined and context|length > 0 %}"
        "{% if has %}{{ context }} {% endif %}Answer: {{ output }}",
        "{% if context.strip() %}{{ context }} {% endif %}Answer: {{ output }}",
        "{% if context.lower() == 'de' %}German. {% endif %}Answer: {{ output }}",
        "{% if context|int >= 3 %}Level {{ context }}. {% endif %}Answer: {{ output }}",
        "{% if context %}Use it.{% else %}There is no context.{% endif %} {{ context }} "
        "Answer: {{ output }}",
    ],
)
def test_an_input_that_is_never_printed_is_not_missing(
    judge, engine, criteria, saved, requests, user, workspace
):
    """ "Missing required input(s)" for an input in a branch that is not taken."""
    template = saved(judge, criteria)
    template.config["required_keys"] = ["context", "source", "output"]
    if "source" not in criteria:
        template.config["required_keys"].remove("source")
    template.save()

    _run_eval(template, {"output": "Gladly!"}, "turing_large", user, workspace)

    assert "Answer: Gladly!" in requests[0]


@pytest.mark.parametrize("engine", ["python_v2", "omega"], indirect=True)
@pytest.mark.parametrize(
    ("criteria", "told"),
    [
        ("Tone: {{ context | default('friendly') }}. {{ output }}", "Tone: friendly."),
        (
            "{% if context is defined %}By {{ context }}{% else %}By manners{% endif %}: "
            "{{ output }}",
            "By manners: Gladly!",
        ),
    ],
)
def test_a_v2_judge_reads_what_the_author_wrote_for_an_absent_input(
    engine, criteria, told, saved, requests, user, workspace
):
    template = saved("AgentEvaluator", criteria)

    _run_eval(template, {"output": "Gladly!"}, "turing_large", user, workspace)

    assert told in requests[0]


NAMES = ["user context", "user.name", "agent-answer", "größe", "回答", "context?"]


@AND_TODAYS_AGENT
@pytest.mark.parametrize("name", NAMES)
def test_every_way_in_names_what_is_missing_whatever_it_is_called(
    judge, engine, name, saved, gate_run, requests, play, user, workspace
):
    """ "Please retry" was all that came for such a name, and it never helped."""
    from model_hub.views.utils.evals import failed_evaluation_reason

    template = saved(judge, f"Is {{{{output}}}} right for {{{{{name}}}}}?")
    template.config |= {
        "required_keys": [name, "output"],
        "template_format": "mustache",
    }
    template.save()
    told = f"Missing required input(s) for eval: {name}."

    assert told in gate_run(template).error_message
    with pytest.raises(Exception) as raised:
        play(template, {"output": "Gladly!"})
    assert told in failed_evaluation_reason(raised.value)
    assert requests == []


PRINTED = "Context: {{ context }} Answer: {{ output }} Pass if it follows."
MEASURED = f"{{% if context|length > 500 %}}Be strict. {{% endif %}}{PRINTED}"


@every_judge
@pytest.mark.parametrize("criteria", [PRINTED, MEASURED], ids=["printed", "measured"])
def test_an_input_that_is_only_printed_is_still_needed(
    judge, engine, criteria, saved, gate_run, task_run, requests, user, workspace
):
    message = "for eval: context."
    template = saved(judge, criteria)

    with pytest.raises(Exception, match=message):
        _run_eval(template, {"output": "Gladly!"}, "turing_large", user, workspace)
    row = gate_run(template)
    assert row.status == StatusChoices.FAILED and message in row.error_message
    entry = task_run(judge, criteria, output="input")
    assert message in json.dumps([entry.error_message, entry.skipped_reason])
    assert requests == []
