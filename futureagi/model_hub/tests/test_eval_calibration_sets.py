"""The corrections a v2 agent judge sees are those of one published set.

Real rows in Postgres and a private ClickHouse database for each test, reached over
its real socket. The embedding model is replaced by one that reads an angle from the
text, so that a test decides how far apart two inputs are. Both ways to the examples
are tested: ``params`` (tasks, playground, API) and ``runner`` (datasets, experiments).
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection, connections, models, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from PIL import Image

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from accounts.models import Organization, User, Workspace
from agentic_eval.core.database import ch_vector
from agentic_eval.core.database.ch_vector import ClickHouseVectorDB
from agentic_eval.core.embeddings import embedding_manager
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from evaluations.engine.params import _get_few_shot_examples
from model_hub.models import evals_metric
from model_hub.models.agent_engine import EvalCalibrationSet
from model_hub.models.choices import OwnerChoices, SourceChoices
from model_hub.models.develop_dataset import Column, Dataset, Row
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    Feedback,
    UserEvalMetric,
)
from model_hub.services import eval_calibration
from model_hub.services.eval_calibration import calibration_ids
from model_hub.tests.test_agent_engine_groups import (  # noqa: F401 -- fixtures
    engine,
    judged_dataset,
)
from model_hub.tests.test_feedback_vector_lifecycle import (  # noqa: F401 -- fixture
    vector_manager,
)
from model_hub.views import eval_runner
from model_hub.views.eval_runner import EvaluationRunner, NativeEvaluationRunner
from model_hub.views.utils import evals as views_evals

pytestmark = pytest.mark.integration

AGENT = {
    "eval_type_id": "AgentEvaluator",
    "output": "Pass/Fail",
    "required_keys": ["prompt"],
}
LLM = {**AGENT, "eval_type_id": "CustomPromptEvaluator"}
UNAVAILABLE = ["calibration_unavailable"]


def at_angle(text):
    """'12 degrees' is 12 degrees away from '0 degrees'."""
    angle = math.radians(float(str(text).split()[0]))
    return [math.cos(angle), math.sin(angle)]


@pytest.fixture
def pool(organization, workspace, user, vector_manager, monkeypatch, engine):  # noqa: F811
    """An agent judge with corrections, on an organization that is on python_v2."""
    engine("python_v2")
    monkeypatch.setattr(embedding_manager.model_manager, "text_model", at_angle)
    template = EvalTemplate.objects.create(
        name="polite",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=dict(AGENT),
    )
    dataset = Dataset.objects.create(
        name="answers", organization=organization, workspace=workspace, user=user
    )
    metric = UserEvalMetric.objects.create(
        name="polite",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=template,
        user=user,
        config={"mapping": {}},
    )

    def embed(feedback, prompt="0 degrees", **inputs):
        inputs = {**({"prompt": prompt} if prompt else {}), **inputs}
        vectors, _ = vector_manager.data_formatter(
            row_dict={
                "feedback_id": str(feedback.id),
                "feedback_comment": feedback.explanation,
                "feedback_value": feedback.value,
                **inputs,
            },
            inputs_formater=list(inputs),
            insert=True,
            eval_id=str(feedback.eval_template_id),
            organization_id=str(feedback.organization_id),
            workspace_id=str(feedback.workspace_id),
        )
        assert vectors

    def correct(text, prompt="0 degrees", *, stored=True, inputs=None, **fields):
        feedback = Feedback.objects.create(
            **{
                "source": "eval_playground",
                "source_id": str(uuid.uuid4()),
                "eval_template": template,
                "organization": organization,
                "workspace": workspace,
                "user": user,
                "value": "Failed",
                "explanation": text,
                **fields,
            }
        )
        if stored:
            embed(feedback, prompt, **(inputs or {}))
        return feedback

    return SimpleNamespace(
        organization=organization,
        workspace=workspace,
        user=user,
        template=template,
        dataset=dataset,
        metric=metric,
        embed=embed,
        correct=correct,
        clickhouse=vector_manager.db_client.client,
    )


def build(pool, *options, template=None, organization=None):
    out = StringIO()
    call_command(
        "build_calibration_set",
        f"--template={(template or pool.template).id}",
        f"--organization={(organization or pool.organization).id}",
        *options,
        stdout=out,
    )
    return out.getvalue().strip()


def publish(pool, **where):
    return build(pool, "--publish", **where)


def by_params(pool, prompt="0 degrees", **where):
    return _get_few_shot_examples(
        where.get("template", pool.template),
        {"prompt": prompt, "trace_context": {"id": "not matched on"}},
        organization_id=str(where.get("organization", pool.organization).id),
    )


def loaded_runner(pool, kind=EvaluationRunner):
    runner = object.__new__(kind)
    EvaluationRunner.__init__(
        runner, user_eval_metric_id=pool.metric.id, is_only_eval=True
    )
    runner.load_user_eval_metric()
    return runner


def by_runner(pool, prompt="0 degrees"):
    return loaded_runner(pool).get_few_shot_examples([prompt], ["prompt"])


both_paths = pytest.mark.parametrize("search", [by_params, by_runner])


def ids(*feedback):
    return [str(one.id) for one in feedback]


# --- what a judge gets ----------------------------------------------------------------


@pytest.mark.django_db
@both_paths
def test_without_a_published_set_a_correction_works_at_once(
    pool,
    engine,  # noqa: F811
    search,
):
    """As on the old loop, which promises it on the screen."""
    assert search(pool).calibration is None
    near = pool.correct("a live correction", "10 degrees")
    nearer = pool.correct("a nearer one", "5 degrees")
    build(pool)  # a draft

    result = search(pool)

    assert result.calibration == {
        "set": None,
        "version": None,
        "used": ids(nearer, near),
        "missing": None,
    }
    assert (result.example_count, result.evidence_gaps) == (2, [])
    engine("python")
    assert list(search(pool)) == list(result)


@pytest.mark.django_db
@both_paths
def test_once_a_set_is_published_only_its_corrections_are_shown(pool, search):
    old = pool.correct("the old correction")
    assert search(pool).calibration["set"] is None
    publish(pool)
    pool.correct("the new correction")

    result = search(pool)

    assert result.calibration["used"] == ids(old)
    assert "the new correction" not in str(result)


@pytest.mark.django_db
def test_the_record_names_only_what_the_live_search_showed(pool):
    """The old formatter gives up at a correction without one of the inputs."""
    pool.correct("whole", "1 degrees", inputs={"response": "1 degrees"})
    pool.correct("without a response", "2 degrees")
    inputs = {"prompt": "0 degrees", "response": "0 degrees "}

    result = _get_few_shot_examples(
        pool.template, inputs, organization_id=str(pool.organization.id)
    )

    shown = [name for name in ("whole", "without a response") if name in str(result)]
    assert len(result.calibration["used"]) == result.example_count == len(shown)


# --- the playground and the preview -----------------------------------------------------


def typed_runner(pool):
    """The playground and the preview give the evaluator's type where a dataset gives
    its evaluation."""
    runner = EvaluationRunner(
        pool.template.config["eval_type_id"],
        format_output=True,
        organization_id=pool.organization.id,
        workspace_id=pool.workspace.id,
    )
    runner.eval_template = pool.template
    return runner


def examples_in(pool, config, **options):
    pool.template.config = dict(config)
    pool.template.save()
    given = {"prompt": "0 degrees", **({"note": ""} if options else {})}
    inputs = typed_runner(pool).map_fields(
        list(given), list(given.values()), pool.template, **options
    )
    return inputs["few_shots"]


@pytest.mark.django_db
@pytest.mark.parametrize("config", [AGENT, LLM], ids=["agent", "llm"])
@pytest.mark.parametrize("loop", ["python", "python_v2"])
def test_a_playground_run_gets_the_corrections(
    pool,
    engine,  # noqa: F811
    loop,
    config,
):
    engine(loop)
    pool.correct("said in the playground")

    assert "said in the playground" in str(examples_in(pool, config))


@pytest.mark.django_db
def test_a_playground_run_gets_the_published_set(pool):
    shown = pool.correct("in the set")
    publish(pool)
    pool.correct("made since")

    result = examples_in(pool, AGENT)

    assert result.calibration["version"] == 1
    assert result.calibration["used"] == ids(shown)


@pytest.mark.django_db
@pytest.mark.parametrize("loop", ["python", "python_v2"])
def test_a_preview_finds_the_corrections_of_its_columns(
    pool,
    engine,  # noqa: F811
    loop,
):
    """Corrections of a dataset are kept under the columns, not under the variables."""
    engine(loop)
    column = str(uuid.uuid4())
    pool.embed(
        pool.correct("on the column", stored=False), None, **{column: "0 degrees"}
    )

    assert "on the column" not in str(examples_in(pool, AGENT))
    result = examples_in(pool, AGENT, columns={"prompt": column, "note": "empty"})
    assert "on the column" in str(result)


@pytest.mark.django_db
@pytest.mark.parametrize("loop", ["python", "python_v2"])
def test_a_preview_and_its_column_read_the_same_correction(
    pool,
    engine,  # noqa: F811
    judged_dataset,  # noqa: F811
    monkeypatch,
    loop,
):
    """Both as the product runs them, up to what the judge's model is sent."""
    engine(loop)
    monkeypatch.setattr(views_evals, "close_old_connections", lambda: None)
    column = str(judged_dataset.answers.id)
    said = pool.correct(
        "polite in our house", stored=False, eval_template=judged_dataset.template
    )
    pool.embed(said, None, **{column: "0 degrees"})

    _, asked_by_column = judged_dataset.grade("0 degrees")
    sent = len(judged_dataset.requests)
    runner = EvaluationRunner(
        "AgentEvaluator",
        is_only_eval=True,
        format_output=True,
        source="dataset_evaluation",
        source_id=str(judged_dataset.template.id),
        organization_id=pool.organization.id,
        workspace_id=pool.workspace.id,
    )
    preview = views_evals.process_eval_for_single_row(
        runner,
        pool.user,
        Row.objects.get(dataset=judged_dataset.dataset),
        {"answer": column},
        {},
        False,
        AgentEvaluator,
        judged_dataset.template,
        False,
        judged_dataset.dataset.source,
        str(judged_dataset.dataset.id),
        model="turing_large",
        runtime_config={"config": {}},
        organization=pool.organization,
    )

    assert preview["output"] == "Passed", preview
    [asked_by_preview] = judged_dataset.requests[sent:]
    assert "polite in our house" in asked_by_column
    assert "polite in our house" in asked_by_preview


@pytest.mark.django_db
def test_a_runner_of_an_evaluation_that_is_not_loaded_still_gets_none(pool):
    pool.correct("a correction")
    runner = typed_runner(pool)
    runner.user_eval_metric_id = str(pool.metric.id)
    assert runner.get_few_shot_examples(["0 degrees"], ["prompt"]) == []


@pytest.mark.django_db
@both_paths
def test_new_feedback_changes_nothing_until_a_new_set_is_published(pool, search):
    old = pool.correct("the old correction")
    publish(pool)
    before = search(pool)
    new = pool.correct("the new correction")

    result = search(pool)

    assert list(result) == list(before) and "the old correction" in str(result)
    assert (result.example_count, result.evidence_gaps) == (1, [])
    first = EvalCalibrationSet.objects.get()
    assert result.calibration == {
        "set": str(first.id),
        "version": 1,
        "used": ids(old),
        "missing": 0,
    }

    publish(pool)
    result = search(pool)
    assert result.calibration["version"] == 2
    assert set(result.calibration["used"]) == set(ids(old, new))


@pytest.mark.django_db
def test_the_frozen_search_finds_what_the_live_search_finds(pool, engine):  # noqa: F811
    """Two inputs, corrections in range and out of range, all distances different."""
    for angle in (3, 40, 7, 60, 12, 1, 25, 18, 33):
        pool.correct(
            f"{angle} away",
            f"{angle} degrees",
            inputs={"response": f"{angle / 2} degrees"},
        )
    publish(pool)
    inputs = {"prompt": "0 degrees", "response": "0 degrees "}

    def examples():
        return _get_few_shot_examples(
            pool.template, inputs, organization_id=str(pool.organization.id)
        )

    frozen = examples()
    engine("python")
    live = examples()

    assert list(frozen) == list(live)
    assert [angle for angle in (1, 3, 7, 12, 18) if f"{angle} away" in str(live)] == [
        1,
        3,
        7,
        12,
        18,
    ]
    assert frozen.example_count == 5 and not hasattr(live, "calibration")


@pytest.mark.django_db
@both_paths
@pytest.mark.parametrize("vectors_removed", [True, False])
def test_a_deleted_correction_is_in_no_later_request(
    pool, monkeypatch, django_capture_on_commit_callbacks, search, vectors_removed
):
    kept, withdrawn = pool.correct("kept"), pool.correct("withdrawn text")
    publish(pool)
    assert "withdrawn text" in str(search(pool))
    if not vectors_removed:
        # Best effort: the error is logged and nobody tries again.
        monkeypatch.setattr(
            evals_metric,
            "revoke_feedback_vectors",
            Mock(side_effect=TimeoutError("ClickHouse is down")),
        )

    with django_capture_on_commit_callbacks(execute=True):
        withdrawn.delete()

    [[live]] = pool.clickhouse.execute("SELECT count() FROM feedbacks WHERE deleted=0")
    assert live == (1 if vectors_removed else 2)
    result = search(pool)
    assert "withdrawn text" not in str(result) and "kept" in str(result)
    assert (result.calibration["used"], result.calibration["missing"]) == (ids(kept), 1)
    assert result.evidence_gaps == []


@pytest.mark.django_db
@both_paths
def test_an_edited_correction_waits_for_the_next_set(pool, search):
    kept, edited = pool.correct("kept"), pool.correct("before the edit")
    publish(pool)
    edited.explanation = "after the edit"
    edited.save()
    pool.embed(edited)

    result = search(pool)

    assert "the edit" not in str(result)
    assert (result.calibration["used"], result.calibration["missing"]) == (ids(kept), 1)
    publish(pool)
    assert "after the edit" in str(search(pool))


@pytest.mark.django_db
@both_paths
@pytest.mark.parametrize(
    "edit",
    [{"explanation": "the new text"}, {"value": "Passed"}, {"explanation": None}],
    ids=["explanation", "value", "explanation-removed"],
)
def test_an_edit_whose_vectors_could_not_be_written_hides_the_old_text(
    pool, monkeypatch, search, edit
):
    kept, edited = pool.correct("kept"), pool.correct("the old text")
    publish(pool)
    assert "the old text" in str(search(pool))
    for field, new in edit.items():
        setattr(edited, field, new)
    edited.save()
    with monkeypatch.context() as broken, pytest.raises(AssertionError):
        _embedding_fails(broken, pool)
        pool.embed(edited)

    [[live]] = pool.clickhouse.execute("SELECT count() FROM feedbacks WHERE deleted=0")
    assert live == 2  # the old vector is still there
    result = search(pool)
    assert "the old text" not in str(result) and "kept" in str(result)
    assert (result.calibration["used"], result.calibration["missing"]) == (ids(kept), 1)
    assert result.evidence_gaps == []

    # A new set does not take the old vector either, and says so.
    assert publish(pool) == "version=2 count=1 without_vector=1 published=yes"
    assert "the old text" not in str(search(pool))
    pool.embed(edited)
    assert publish(pool) == "version=3 count=2 without_vector=0 published=yes"
    assert set(search(pool).calibration["used"]) == set(ids(kept, edited))


@pytest.mark.django_db
@both_paths
def test_a_new_verdict_without_a_new_comment_is_seen(pool, search):
    """The playground then embeds the correction without a comment, while the row keeps
    the earlier one, which argued for the other verdict."""
    one = pool.correct("the old argument", value="Passed")
    one.value = "Failed"
    one.save()
    pool.embed(SimpleNamespace(**{**vars(one), "explanation": None}))

    assert publish(pool) == "version=1 count=1 without_vector=0 published=yes"
    result = search(pool)
    assert (result.calibration["used"], result.calibration["missing"]) == (ids(one), 0)
    assert "Corrected Label: Failed" in str(result)
    assert "the old argument" not in str(result)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("explanation", "value"),
    [
        ("It isn't \\polite\\, it's \"rude\"\n\tand ends with a quote'", "Failed"),
        ("select", "NULL"),  # words that the vector store quotes
        ("", "Failed"),
        (None, "Failed"),
        ("Unhöflich 🙅", "['a', 'b']"),
        ("5", "0.5"),
    ],
)
def test_a_correction_is_current_whatever_it_is_written_with(pool, explanation, value):
    """The vector store writes some characters in another way than the database."""
    one = pool.correct(explanation, value=value)
    assert publish(pool) == "version=1 count=1 without_vector=0 published=yes"
    result = by_params(pool)
    assert (result.calibration["used"], result.calibration["missing"]) == (ids(one), 0)


@pytest.mark.django_db
def test_a_vector_of_before_the_signs_were_kept_is_still_current(pool, monkeypatch):
    """Until January 2027 a vector held the texts of a correction without their signs."""
    monkeypatch.setattr(
        ch_vector, "_with_texts_as_written", lambda given, cleaned: cleaned
    )
    one = pool.correct("3/4 > 0.5, it's rude", value="Too short / wrong?")
    assert publish(pool) == "version=1 count=1 without_vector=0 published=yes"

    result = by_params(pool)

    assert (result.calibration["used"], result.calibration["missing"]) == (ids(one), 0)


@pytest.mark.django_db
def test_a_shared_template_never_shows_one_customer_the_words_of_another(pool):
    shared = EvalTemplate.no_workspace_objects.create(
        name="built in", owner=OwnerChoices.SYSTEM.value, config=dict(AGENT)
    )
    # Saving gave it the organization of this test. A built-in one has none.
    EvalTemplate.no_workspace_objects.filter(id=shared.id).update(
        organization=None, workspace=None
    )
    shared.refresh_from_db()
    other = Organization.objects.create(name="other")
    theirs = pool.correct(
        "their words", eval_template=shared, organization=other, workspace=None
    )
    ours = pool.correct("our words", eval_template=shared)

    assert publish(pool, template=shared).startswith("version=1 count=1 ")
    assert by_params(pool, template=shared).calibration["used"] == ids(ours)
    # They have no set yet, and ours is not theirs: they get their own corrections.
    assert calibration_ids(shared.id, other.id, None) is None
    result = by_params(pool, template=shared, organization=other)
    assert (result.calibration["set"], result.calibration["used"]) == (
        None,
        ids(theirs),
    )
    assert "our words" not in str(result)

    # Even a set that names a stranger's corrections shows nothing of them.
    EvalCalibrationSet.objects.create(
        eval_template=shared,
        organization=pool.organization,
        version=2,
        published_at=timezone.now(),
        entries=_entries(pool, theirs, ours),
    )
    result = by_params(pool, template=shared)
    assert "their words" not in str(result) and "our words" in str(result)
    assert result.calibration["missing"] == 1


def _entries(pool, *feedback):
    """Entries for these corrections, whoever they belong to."""
    rows = pool.clickhouse.execute(
        "SELECT metadata.key, metadata.value FROM feedbacks WHERE deleted = 0"
    )
    stored = [dict(zip(keys, values, strict=True)) for keys, values in rows]
    revisions = {row["feedback_id"]: row["feedback_revision"] for row in stored}
    return [{"feedback_id": one, "revision": revisions[one]} for one in ids(*feedback)]


@pytest.mark.django_db
def test_the_vectors_alone_do_not_open_another_customers_correction(pool):
    """The database says the correction is ours, its vectors say it is not."""
    ours = pool.correct("our words")
    moved = pool.correct("their words")
    entries = _entries(pool, ours, moved)
    pool.clickhouse.execute(
        "ALTER TABLE feedbacks UPDATE `metadata.value` ="
        " arrayMap((k, v) -> if(k = 'organization_id', %(other)s, v),"
        " metadata.key, metadata.value)"
        " WHERE has(metadata.value, %(id)s) SETTINGS mutations_sync = 2",
        {"other": str(uuid.uuid4()), "id": str(moved.id)},
    )
    EvalCalibrationSet.objects.create(
        eval_template=pool.template,
        organization=pool.organization,
        version=1,
        published_at=timezone.now(),
        entries=entries,
    )
    result = by_params(pool)
    assert (result.calibration["used"], result.calibration["missing"]) == (ids(ours), 1)


@pytest.mark.django_db
def test_a_dataset_sees_the_corrections_of_its_own_workspace(pool):
    private = Workspace.objects.create(
        name="private", organization=pool.organization, created_by=pool.user
    )
    here = pool.correct("from here")
    there = pool.correct("from the private workspace", workspace=private)
    publish(pool)

    # As the live search does: datasets by workspace, everything else by customer.
    assert by_runner(pool).calibration["used"] == ids(here)
    assert by_runner(pool).calibration["missing"] == 0
    assert set(by_params(pool).calibration["used"]) == set(ids(here, there))


@pytest.mark.django_db
def test_an_optimizer_gets_only_what_is_both_in_the_set_and_in_its_dataset(pool):
    column = Column.objects.create(
        dataset=pool.dataset,
        name="polite",
        data_type="text",
        source=SourceChoices.EVALUATION.value,
        source_id=str(pool.metric.id),
    )
    row = Row.objects.create(dataset=pool.dataset, order=0)
    on_the_dataset = {
        "source": "dataset",
        "source_id": str(column.id),
        "row_id": str(row.id),
        "user_eval_metric": pool.metric,
    }
    elsewhere = pool.correct("made elsewhere")
    in_both = pool.correct("made on the dataset", **on_the_dataset)
    publish(pool)
    pool.correct("made on the dataset, not in the set", **on_the_dataset)

    def optimizer():
        runner = loaded_runner(pool)
        runner.optimize = SimpleNamespace(
            dataset=pool.dataset, dataset_id=pool.dataset.id
        )
        return runner.get_few_shot_examples(["0 degrees"], ["prompt"])

    assert elsewhere and optimizer().calibration["used"] == ids(in_both)
    Feedback.objects.filter(user_eval_metric=pool.metric).update(deleted=True)
    nothing = optimizer()
    assert list(nothing) == []
    assert (nothing.calibration["version"], nothing.calibration["used"]) == (1, [])


# --- the same choice every time ---------------------------------------------------------


@pytest.mark.django_db
@both_paths
@pytest.mark.parametrize("batch", [1000, 7])
def test_equal_distances_are_decided_by_id_however_the_rows_lie_on_disk(
    pool, monkeypatch, search, batch
):
    """More ties than one query returns: ClickHouse itself has to order them."""
    monkeypatch.setattr(eval_calibration, "ID_BATCH_SIZE", batch)
    # The lowest ids come last: a cut before the ids are compared always loses them.
    corrections = [
        pool.correct(f"correction {number}", id=uuid.UUID(int=26 - number))
        for number in range(26)
    ]
    publish(pool)
    lowest = ids(*corrections[:-6:-1])

    assert search(pool).calibration["used"] == lowest
    pool.clickhouse.execute("OPTIMIZE TABLE feedbacks FINAL")
    assert search(pool).calibration["used"] == lowest


CHILD = """
import json, os, sys
from types import SimpleNamespace

import django

django.setup()
from django.db import connection

connection.settings_dict["NAME"] = os.environ["PARENT_DATABASE"]
from agentic_eval.core.embeddings import embedding_manager

embedding_manager.model_manager = SimpleNamespace(
    _use_serving=True, text_model=lambda text: [1.0, 0.0]
)
embedding_manager.serving_available = lambda: True
from evaluations.engine.params import _get_few_shot_examples
from model_hub.models.evals_metric import EvalTemplate

template = EvalTemplate.no_workspace_objects.get(id=sys.argv[1])
result = _get_few_shot_examples(
    template, {"prompt": "0 degrees"}, organization_id=sys.argv[2]
)
print("ANSWER", json.dumps([result.calibration, list(result), hash("a string")]))
"""


@pytest.mark.django_db(transaction=True)
def test_two_processes_with_different_hash_seeds_show_the_same_examples(pool):
    for number in range(12):
        pool.correct(f"correction {number}")
    publish(pool)
    vectors = ch_vector.get_clickhouse_client_kwargs()

    def another_process(seed):
        done = subprocess.run(
            [
                sys.executable,
                "-c",
                CHILD,
                str(pool.template.id),
                str(pool.organization.id),
            ],
            env={
                **os.environ,
                "PYTHONHASHSEED": seed,
                "PARENT_DATABASE": connection.settings_dict["NAME"],
                "AGENT_ENGINE_EVAL": "python_v2",
                "AGENT_ENGINE_ORGS": "",
                "CH_HOST": str(vectors["host"]),
                "CH_PORT": str(vectors["port"]),
                "CH_USERNAME": str(vectors["user"]),
                "CH_PASSWORD": str(vectors["password"]),
                "CH_DATABASE": str(vectors["database"]),
            },
            cwd=Path(eval_runner.__file__).parents[2],
            capture_output=True,
            text=True,
            timeout=300,
        )
        lines = [line for line in done.stdout.splitlines() if "ANSWER " in line]
        assert lines, done.stderr[-2000:]
        return json.loads(lines[-1].split("ANSWER ", 1)[1])

    one, two = another_process("1"), another_process("2")
    here = by_params(pool)

    assert one[2] != two[2]  # the processes do hash differently
    assert one[:2] == two[:2] == [here.calibration, list(here)]
    assert len(here.calibration["used"]) == 5


# --- a search that could not run ----------------------------------------------------------


def _no_serving(monkeypatch, _pool):
    monkeypatch.setattr(embedding_manager, "serving_available", lambda: False)


def _embedding_fails(monkeypatch, _pool):
    monkeypatch.setattr(
        embedding_manager.model_manager,
        "text_model",
        Mock(side_effect=RuntimeError("model serving 503")),
    )


def _embedding_is_empty(monkeypatch, _pool):
    monkeypatch.setattr(embedding_manager.model_manager, "text_model", lambda text: [])


def _search_query_fails(monkeypatch, _pool):
    """ClickHouse refuses to compare vectors of different lengths."""
    monkeypatch.setattr(
        embedding_manager.model_manager, "text_model", lambda text: [1.0, 0.0, 0.0]
    )


def _table_is_gone(_monkeypatch, pool):
    pool.clickhouse.execute("DROP TABLE feedbacks SYNC")


def _clickhouse_is_down(monkeypatch, _pool):
    nobody_listens = {**ch_vector.get_clickhouse_client_kwargs(), "port": 1}
    monkeypatch.setattr(
        ch_vector, "get_clickhouse_client_kwargs", lambda: dict(nobody_listens)
    )


def _postgres_read_fails(monkeypatch, _pool):
    monkeypatch.setattr(
        Feedback, "no_workspace_objects", Mock(filter=Mock(side_effect=DatabaseError))
    )


@pytest.mark.django_db
@both_paths
@pytest.mark.parametrize(
    ("breaks", "missing"),
    [
        (_no_serving, 0),
        (_embedding_fails, 0),
        (_embedding_is_empty, 0),
        (_search_query_fails, 0),
        (_table_is_gone, None),
        (_clickhouse_is_down, None),
        (_postgres_read_fails, None),
    ],
)
def test_a_search_that_failed_is_not_reported_as_nothing_similar(
    pool, monkeypatch, search, breaks, missing
):
    pool.correct("a correction")
    publish(pool)
    breaks(monkeypatch, pool)

    result = search(pool)

    assert (list(result), result.evidence_gaps) == ([], UNAVAILABLE)
    assert result.calibration == {
        "set": str(EvalCalibrationSet.objects.get().id),
        "version": 1,
        "used": [],
        "missing": missing,
    }


@pytest.mark.django_db
def test_one_failed_input_does_not_change_the_examples_silently(pool, monkeypatch):
    """Without the check the judge would get the nearest for the other input alone."""
    pool.correct("a correction", inputs={"response": "0 degrees"})
    publish(pool)

    def second_fails(text):
        if text == "5 degrees":
            raise TimeoutError
        return at_angle(text)

    monkeypatch.setattr(embedding_manager.model_manager, "text_model", second_fails)
    result = _get_few_shot_examples(
        pool.template,
        {"prompt": "0 degrees", "response": "5 degrees"},
        organization_id=str(pool.organization.id),
    )
    assert (list(result), result.evidence_gaps) == ([], UNAVAILABLE)


@pytest.mark.django_db
@both_paths
@pytest.mark.parametrize(
    "breaks", [None, _embedding_fails, _table_is_gone, _postgres_read_fails]
)
def test_every_search_closes_its_connections(pool, monkeypatch, search, breaks):
    pool.correct("a correction")
    publish(pool)
    if breaks is not None:
        breaks(monkeypatch, pool)
    opened, closed = [], []
    connect, close = ClickHouseVectorDB.__init__, ClickHouseVectorDB.close

    def recorded_connect(self, *args, **kwargs):
        opened.append(self)
        connect(self, *args, **kwargs)

    def recorded_close(self):
        closed.append(self)
        close(self)

    monkeypatch.setattr(ClickHouseVectorDB, "__init__", recorded_connect)
    monkeypatch.setattr(ClickHouseVectorDB, "close", recorded_close)

    result = search(pool)

    assert result.evidence_gaps == ([] if breaks is None else UNAVAILABLE)
    assert opened and {id(one) for one in opened} == {id(one) for one in closed}


@pytest.mark.django_db
@both_paths
def test_a_set_that_cannot_be_read_is_not_reported_as_no_set(pool, monkeypatch, search):
    pool.correct("a correction")
    publish(pool)
    monkeypatch.setattr(
        eval_calibration, "calibration_ids", Mock(side_effect=DatabaseError)
    )
    result = search(pool)
    assert (list(result), result.calibration) == ([], None)
    assert result.evidence_gaps == UNAVAILABLE


@pytest.mark.django_db
def test_a_correction_without_one_of_the_inputs_is_still_shown(pool):
    """The formatter stops at the first missing input, and what it returned until
    then was taken for all examples."""
    with_both = pool.correct("gave both", inputs={"response": "1 degrees"})
    without = pool.correct("gave one")
    publish(pool)

    result = _get_few_shot_examples(
        pool.template,
        {"prompt": "0 degrees", "response": "80 degrees"},
        organization_id=str(pool.organization.id),
    )

    assert result.evidence_gaps == []
    assert set(result.calibration["used"]) == set(ids(with_both, without))
    assert "gave both" in str(result) and "gave one" in str(result)
    # The instruction, then for each correction the shared input and what was said.
    assert len(result) == 1 + 2 * 2


@pytest.mark.django_db
@pytest.mark.parametrize("copied", [True, False])
def test_an_image_that_cannot_be_copied_is_not_an_example_that_was_shown(
    pool, monkeypatch, copied
):
    address = "https://pictures.example.com/cat.png"
    picture = BytesIO()
    Image.new("RGB", (2, 2)).save(picture, "PNG")
    copy = Mock(return_value="https://files.example.com/copy.png")
    if not copied:
        copy.side_effect = ConnectionError("no object storage")
    for name, value in {
        # Nothing is fetched here: the address is a picture because this says so.
        "detect_input_type": lambda one: {"type": "image" if one == address else ""},
        "image_bytes_from_url_or_base64": lambda url: picture.getvalue(),
        "open_image_from_url": lambda url, **_: Image.open(picture),
        "upload_image_to_s3": copy,
    }.items():
        monkeypatch.setattr(embedding_manager, name, value)
    embedding_manager.model_manager.image_model = lambda image: [1.0, 0.0]
    seen = pool.correct("about the picture", inputs={"picture": address})
    publish(pool)

    result = _get_few_shot_examples(
        pool.template,
        {"prompt": "0 degrees", "picture": address},
        organization_id=str(pool.organization.id),
    )

    assert copy.called
    if copied:
        assert "copy.png" in str(result) and "about the picture" in str(result)
        assert (result.calibration["used"], result.evidence_gaps) == (ids(seen), [])
    else:
        assert (list(result), result.calibration["used"]) == ([], [])
        assert result.evidence_gaps == UNAVAILABLE


@pytest.mark.django_db
def test_nothing_near_and_nothing_to_search_with_are_no_failures(pool):
    pool.correct("a correction")
    publish(pool)

    far = by_params(pool, "90 degrees")
    without_inputs = _get_few_shot_examples(
        pool.template,
        {"trace_context": {"id": 1}},
        organization_id=str(pool.organization.id),
    )

    for result in (far, without_inputs):
        assert (list(result), result.evidence_gaps) == ([], [])
        assert (result.calibration["used"], result.calibration["missing"]) == ([], 0)


@pytest.mark.django_db
def test_a_run_without_a_workspace_does_not_search_everywhere(pool):
    pool.correct("a correction")
    publish(pool)
    runner = EvaluationRunner(
        user_eval_metric_id=None,
        format_output=True,
        organization_id=pool.organization.id,
        workspace_id=None,
    )
    runner.eval_template = pool.template
    result = runner.get_few_shot_examples(["0 degrees"], ["prompt"])
    assert (list(result), result.evidence_gaps) == ([], UNAVAILABLE)


# --- experiments: two searches, one record --------------------------------------------------


@pytest.fixture
def experiment_runner(pool):
    """Reads feedback under the snapshot's column ids and under the dataset's own."""
    runner = loaded_runner(pool, NativeEvaluationRunner)
    runner._native_source_column_ids = {"snapshot": "prompt"}

    def correct_on_the_experiment(text):
        feedback = pool.correct(text, stored=False)
        pool.embed(feedback, None, snapshot="0 degrees")
        return feedback

    runner.correct = correct_on_the_experiment
    return runner


@pytest.mark.django_db
def test_an_experiment_records_both_searches_as_one(pool, experiment_runner):
    here = experiment_runner.correct("on the experiment")
    there = pool.correct("on the dataset")
    pool.correct("deleted since").delete()
    gone = pool.correct("deleted later")
    publish(pool)
    gone.delete()

    result = experiment_runner.get_few_shot_examples(["0 degrees"], ["snapshot"])

    assert result.calibration["used"] == ids(here, there)
    assert result.calibration["missing"] == 1
    assert (result.example_count, result.evidence_gaps) == (2, [])
    texts = [block["text"] for block in result]
    assert len(texts) == 5 and texts.count(texts[0]) == 1  # one instruction block
    assert "on the experiment" in texts[2] and "on the dataset" in texts[4]


@pytest.mark.django_db
def test_an_experiment_keeps_a_record_when_one_search_or_both_find_nothing(
    pool, experiment_runner, monkeypatch
):
    only = pool.correct("on the dataset")
    publish(pool)

    def search():
        return experiment_runner.get_few_shot_examples(["0 degrees"], ["snapshot"])

    assert search().calibration["used"] == ids(only)
    assert "on the dataset" in str(search())
    _no_serving(monkeypatch, pool)
    failed = search()
    assert (list(failed), failed.evidence_gaps) == ([], UNAVAILABLE)
    assert failed.calibration["version"] == 1


# --- everything else keeps the live search ---------------------------------------------------


@pytest.fixture
def live_calls(monkeypatch):
    """Every call of the live search, which still runs."""
    calls = []
    real = embedding_manager.EmbeddingManager.retrieve_avg_rag_based_examples

    def recorded(self, **kwargs):
        calls.append(({key: str(value) for key, value in kwargs.items()}, self))
        return real(self, **kwargs)

    monkeypatch.setattr(
        embedding_manager.EmbeddingManager, "retrieve_avg_rag_based_examples", recorded
    )
    return calls


@pytest.mark.django_db
@pytest.mark.parametrize("search", [by_params, by_runner])
@pytest.mark.parametrize("case", ["switch off", "legacy group", "LLM judge"])
def test_legacy_runs_and_llm_judges_keep_the_live_search(
    pool,
    engine,  # noqa: F811
    live_calls,
    search,
    case,
):
    pool.correct("in the set")
    publish(pool)
    pool.correct("made since")
    if case == "switch off":
        engine("python")
    elif case == "LLM judge":
        pool.template.config = dict(LLM)
        pool.template.save()

    from model_hub.models.agent_engine import AgentEngineGroup
    from model_hub.services.agent_engine_groups import engine_group

    if case == "legacy group":
        AgentEngineGroup.objects.create(
            kind="eval_column",
            object_id=pool.metric.id,
            organization=pool.organization,
            profile="legacy",
        )
    with (
        CaptureQueriesContext(connection) as queries,
        engine_group("eval_column", pool.metric.id),
    ):
        result = search(pool)

    assert "in the set" in str(result) and "made since" in str(result)
    assert not hasattr(result, "calibration")
    [(call, manager)] = live_calls
    assert type(manager.db_client) is ClickHouseVectorDB
    workspace_id = str(pool.workspace.id) if search is by_runner else "None"
    assert call == {
        "eval_id": str(pool.template.id),
        "inputs": "['0 degrees']",
        "input_cols": "['prompt']",
        "organization_id": str(pool.organization.id),
        "workspace_id": workspace_id,
    }
    asked = [query["sql"] for query in queries]
    assert not [sql for sql in asked if "evalcalibrationset" in sql]
    if case != "legacy group":
        assert not [sql for sql in asked if "agentenginegroup" in sql]


class _ReadKeys(dict):
    """A template's settings that remember which keys were read."""

    def __init__(self, *args):
        super().__init__(*args)
        self.read = []

    def get(self, key, default=None):
        self.read.append(key)
        return super().get(key, default)


@pytest.mark.django_db
@both_paths
def test_with_the_switch_off_the_frozen_search_is_not_even_loaded(
    pool,
    engine,  # noqa: F811
    monkeypatch,
    search,
):
    pool.correct("a correction")
    engine("python")
    # An import of it fails from now on.
    monkeypatch.setitem(sys.modules, "model_hub.services.eval_calibration", None)

    assert "a correction" in str(search(pool))
    engine("python_v2")
    with pytest.raises(ImportError):
        search(pool)


@pytest.mark.django_db
def test_with_the_switch_off_nothing_new_is_read_from_the_template(pool, engine):  # noqa: F811
    pool.correct("a correction")
    engine("python")
    pool.template.config = settings = _ReadKeys(AGENT)
    assert "a correction" in str(by_params(pool))
    assert settings.read == ["optional_keys", "required_keys"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "keys",
    [
        {"required_keys": [{"name": "prompt"}]},
        {"required_keys": 5},
        {"optional_keys": [["prompt"]]},
    ],
)
def test_with_the_switch_off_malformed_keys_still_only_cost_the_examples(
    pool,
    engine,  # noqa: F811
    keys,
):
    pool.correct("a correction")
    engine("python")
    pool.template.config = {**AGENT, **keys}
    assert by_params(pool) == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("today", "pinned", "frozen"), [(AGENT, LLM, False), (LLM, AGENT, True)]
)
def test_the_version_that_runs_decides_which_search_it_gets(
    pool, today, pinned, frozen
):
    pool.correct("in the set")
    publish(pool)
    pool.correct("made since")
    pool.template.config = dict(today)
    pool.template.save()
    pool.metric.pinned_version = EvalTemplateVersion.objects.create(
        eval_template=pool.template,
        version_number=1,
        config_snapshot=dict(pinned),
        organization=pool.organization,
        workspace=pool.workspace,
    )
    pool.metric.save()

    result = by_runner(pool)

    assert ("made since" in str(result)) is not frozen
    assert hasattr(result, "calibration") is frozen


@pytest.mark.django_db
def test_an_experiment_with_the_switch_off_gets_the_list_it_always_got(
    pool,
    engine,  # noqa: F811
    experiment_runner,
):
    experiment_runner.correct("on the experiment")
    pool.correct("on the dataset")
    engine("python")
    result = experiment_runner.get_few_shot_examples(["0 degrees"], ["snapshot"])
    assert type(result) is list and len(result) == 5


# --- a real judge ------------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_judge_reads_the_set_and_never_again_a_withdrawn_correction(
    pool,
    judged_dataset,  # noqa: F811
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    pool.template = judged_dataset.template
    # The dataset stores its feedback under the ids of its columns.
    column = str(judged_dataset.answers.id)
    kept, withdrawn = (
        pool.correct(text, eval_template=pool.template, inputs={column: "0 degrees"})
        for text in ("KEPT-CORRECTION", "WITHDRAWN-CORRECTION")
    )
    publish(pool)

    record, sent = judged_dataset.grade("0 degrees")
    assert "KEPT-CORRECTION" in sent and "WITHDRAWN-CORRECTION" in sent
    assert set(record["calibration"]["used"]) == set(ids(kept, withdrawn))

    monkeypatch.setattr(
        evals_metric, "revoke_feedback_vectors", Mock(side_effect=TimeoutError)
    )
    with django_capture_on_commit_callbacks(execute=True):
        withdrawn.delete()
    record, sent = judged_dataset.grade("0 degrees")
    assert "KEPT-CORRECTION" in sent and "WITHDRAWN-CORRECTION" not in sent
    assert record["calibration"] == {
        "set": str(EvalCalibrationSet.objects.get().id),
        "version": 1,
        "used": ids(kept),
        "missing": 1,
    }
    assert record["evidence_gaps"] == []

    _no_serving(monkeypatch, pool)
    record, sent = judged_dataset.grade("0 degrees")
    assert "CORRECTION" not in sent
    assert record["evidence_gaps"] == UNAVAILABLE


# --- the set itself ------------------------------------------------------------------------------


@pytest.fixture
def make_set(organization, workspace):
    template = EvalTemplate.objects.create(
        name="t", organization=organization, workspace=workspace, config=dict(AGENT)
    )

    def make(**fields):
        return EvalCalibrationSet.objects.create(
            **{
                "eval_template": template,
                "organization": organization,
                "version": 1,
                "entries": [entry()],
                "published_at": timezone.now(),
                **fields,
            }
        )

    return make


def entry(**changes):
    return {"feedback_id": str(uuid.uuid4()), "revision": str(uuid.uuid4()), **changes}


def _save(one):
    one.entries = []
    one.save()


def _update(one):
    EvalCalibrationSet.objects.filter(pk=one.pk).update(entries=[])


def _bulk_update(one):
    one.entries = []
    EvalCalibrationSet.objects.bulk_update([one], ["entries"])


def _delete(one):
    one.delete()


def _delete_many(one):
    EvalCalibrationSet.objects.filter(pk=one.pk).delete()


changes = pytest.mark.parametrize(
    "change", [_save, _update, _bulk_update, _delete, _delete_many]
)


@pytest.mark.django_db
@changes
def test_a_published_set_refuses_changes(make_set, change):
    published = make_set()
    stored = EvalCalibrationSet.objects.values().get()
    with (
        pytest.raises(ValidationError, match="published calibration set"),
        transaction.atomic(),
    ):
        change(published)
    assert EvalCalibrationSet.objects.values().get() == stored


@pytest.mark.django_db
def test_a_bulk_insert_neither_writes_over_a_set_nor_takes_text(make_set):
    published = make_set()
    stored = EvalCalibrationSet.objects.values().get()

    def another(version, *entries):
        return EvalCalibrationSet(
            eval_template_id=published.eval_template_id,
            organization_id=published.organization_id,
            version=version,
            entries=list(entries),
        )

    fields = ["entries"], ["eval_template", "organization", "version"]
    for upsert in (
        lambda one: EvalCalibrationSet.objects.bulk_create(
            [one],
            update_conflicts=True,
            update_fields=fields[0],
            unique_fields=fields[1],
        ),
        lambda one: EvalCalibrationSet.objects.bulk_create([one], None, False, True),
    ):
        with pytest.raises(ValidationError, match="published calibration set"):
            upsert(another(1, entry()))
    with pytest.raises(ValidationError, match="both UUIDs"):
        EvalCalibrationSet.objects.bulk_create([another(2, {"text": "their words"})])
    assert EvalCalibrationSet.objects.values().get() == stored

    EvalCalibrationSet.objects.bulk_create(one for one in [another(2, entry())])
    assert EvalCalibrationSet.objects.count() == 2


@pytest.mark.django_db
@changes
def test_a_draft_can_be_changed(make_set, change):
    change(make_set(published_at=None))
    assert [one.entries for one in EvalCalibrationSet.objects.all()] in ([], [[]])


@pytest.mark.django_db
def test_a_published_set_goes_with_its_template_and_outlives_its_author(
    make_set, organization
):
    author = User.objects.create_user(
        email="author@example.com", password="x", organization=organization
    )
    published = make_set(created_by=author)

    models.QuerySet(User).filter(pk=author.pk).delete()
    published.refresh_from_db()
    assert published.created_by is None

    models.QuerySet(EvalTemplate).filter(pk=published.eval_template_id).delete()
    assert not EvalCalibrationSet.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "entries",
    [
        [entry(text="what the customer wrote")],
        [entry(**{"what the customer wrote": str(uuid.uuid4())})],
        [entry(feedback_id="what the customer wrote")],
        [entry(revision=None)],
        [{"feedback_id": str(uuid.uuid4())}],
        [entry(feedback_id=str(uuid.UUID(int=1))) for _ in range(2)],
        ["what the customer wrote"],
        {"text": "what the customer wrote"},
    ],
)
def test_a_set_holds_ids_and_nothing_else(make_set, entries):
    with pytest.raises(ValidationError) as refusal:
        make_set(entries=entries)
    assert "customer wrote" not in str(refusal.value)
    assert not EvalCalibrationSet.objects.exists()


# --- the command -----------------------------------------------------------------------------------


@pytest.mark.django_db
def test_the_command_freezes_the_live_corrections_in_order(pool):
    first, second = pool.correct("first"), pool.correct("second")
    pool.correct("deleted").delete()
    pool.correct("never embedded", stored=False)
    other = Organization.objects.create(name="other")
    pool.correct("of another customer", organization=other, workspace=None)

    assert build(pool) == "version=1 count=2 without_vector=1 published=no"
    assert calibration_ids(pool.template.id, pool.organization.id, None) is None
    said = build(pool, "--publish", f"--by={pool.user.email}")
    assert said == "version=2 count=2 without_vector=1 published=yes"

    newest = calibration_ids(pool.template.id, pool.organization.id, pool.workspace.id)
    assert newest is not None and newest.version == 2
    assert newest.entries == _entries(pool, first, second)
    assert newest.created_by == pool.user


@pytest.mark.django_db
def test_a_correction_with_two_live_revisions_is_left_out(pool):
    """An edit whose clean-up failed: which text is the current one is not known."""
    edited = pool.correct("before")
    pool.clickhouse.execute(
        "INSERT INTO feedbacks (id, eval_id, vector, metadata.key, metadata.value)"
        " SELECT generateUUIDv4(), eval_id, vector, metadata.key,"
        " arrayMap((k, v) -> if(k = 'feedback_revision',"
        " toString(generateUUIDv4()), v), metadata.key, metadata.value)"
        " FROM feedbacks WHERE has(metadata.value, %(id)s)",
        {"id": str(edited.id)},
    )
    assert publish(pool) == "version=1 count=0 without_vector=1 published=yes"
    result = by_params(pool)
    assert (list(result), result.calibration["version"]) == ([], 1)


@pytest.mark.django_db
def test_a_template_without_corrections_or_vectors_gets_an_empty_set(pool):
    assert publish(pool) == "version=1 count=0 without_vector=0 published=yes"
    # An install that never embedded anything has no table.
    pool.correct("never embedded", stored=False)
    pool.clickhouse.execute("DROP TABLE feedbacks SYNC")
    assert publish(pool) == "version=2 count=0 without_vector=1 published=yes"
    result = by_params(pool)
    assert result.calibration["version"] == 2
    assert (list(result), result.calibration["missing"]) == ([], 0)


@pytest.mark.django_db
def test_the_command_refuses_a_template_of_somebody_else(pool):
    other = Organization.objects.create(name="other")
    with pytest.raises(CommandError, match="neither built in nor owned"):
        publish(pool, organization=other)
    with pytest.raises(CommandError, match="no organization"):
        publish(pool, organization=SimpleNamespace(id=uuid.uuid4()))
    with pytest.raises(CommandError, match="names nobody"):
        build(pool, "--by=nobody@example.com")
    assert not EvalCalibrationSet.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_two_builds_at_once_get_two_versions(pool, monkeypatch):
    pool.correct("a correction")
    together = threading.Barrier(2)
    real = eval_calibration.feedback_vector_revisions

    def both_have_read(*args, **kwargs):
        together.wait(60)
        return real(*args, **kwargs)

    monkeypatch.setattr(
        "model_hub.management.commands.build_calibration_set.feedback_vector_revisions",
        both_have_read,
    )

    def work(_number):
        try:
            return publish(pool)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as workers:
        said = sorted(workers.map(work, range(2)))
    assert [line.split()[0] for line in said] == ["version=1", "version=2"]
