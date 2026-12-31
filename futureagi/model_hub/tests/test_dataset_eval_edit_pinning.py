"""Editing a dataset evaluation keeps, or moves to, exactly the version asked for.

Every case also scores the dataset with the real evaluator code of the version.
"""

import pytest

from model_hub.models.choices import SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.tasks.user_evaluation import process_evaluation_single_task
from model_hub.tests.recorded_experiments import (
    add_version,
    make_code_eval,
    make_dataset,
    run_code_evals_locally,
)

pytestmark = pytest.mark.django_db

V1 = "def evaluate(**kwargs):\n    return 0.11\n"
V2 = "def evaluate(**kwargs):\n    return 0.88\n"


@pytest.fixture
def world(auth_client, organization, workspace, user, monkeypatch, settings):
    run_code_evals_locally(monkeypatch, settings)
    dataset = make_dataset(organization, workspace, user)
    template = make_code_eval(organization, workspace, V1)
    first = template.versions.get()
    second = add_version(template, V2)
    response = auth_client.post(
        f"/model-hub/develops/{dataset.id}/add_user_eval/",
        {
            "name": "pinned_score",
            "template_id": str(template.id),
            "pinned_version_id": str(first.id),
            "config": {"mapping": {"output": dataset.column_order[0]}, "config": {}},
            "run": True,
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    dataset.refresh_from_db()
    metric = UserEvalMetric.no_workspace_objects.get(dataset=dataset)
    assert metric.pinned_version_id == first.id
    return dataset, template, first, second, metric


def make_default(template, version):
    EvalTemplateVersion.objects.filter(eval_template=template).update(is_default=False)
    EvalTemplateVersion.objects.filter(pk=version.pk).update(is_default=True)
    # The template's row follows its default version.
    template.config = version.config_snapshot
    template.save(update_fields=["config"])


def pin(metric, version):
    UserEvalMetric.no_workspace_objects.filter(pk=metric.pk).update(
        pinned_version=version
    )


def edit(client, dataset, metric, **body):
    body.setdefault("config", {"mapping": {"output": dataset.column_order[0]}})
    response = client.post(
        f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
        {"run": True, **body},
        format="json",
    )
    assert response.status_code == 200, response.data
    metric.refresh_from_db()
    return metric


def scores(dataset, metric):
    UserEvalMetric.no_workspace_objects.filter(pk=metric.pk).update(
        status=StatusType.RUNNING.value
    )
    process_evaluation_single_task._original_func(
        {"type": "single", "eval_id": str(metric.id)}
    )
    column = Column.no_workspace_objects.get(
        dataset=dataset, source=SourceChoices.EVALUATION.value, source_id=str(metric.id)
    )
    return {
        float(value)
        for value in Cell.no_workspace_objects.filter(column=column).values_list(
            "value", flat=True
        )
    }


def test_selecting_v2_over_a_v1_default_pins_and_runs_v2(auth_client, world):
    dataset, template, _first, second, metric = world

    edit(auth_client, dataset, metric, pinned_version_id=str(second.id))

    assert metric.pinned_version_id == second.id
    assert template.versions.count() == 2
    assert scores(dataset, metric) == {0.88}


def test_selecting_v1_over_a_v2_default_pins_and_runs_v1(auth_client, world):
    dataset, template, first, second, metric = world
    make_default(template, second)
    pin(metric, second)

    edit(auth_client, dataset, metric, pinned_version_id=str(first.id))

    assert metric.pinned_version_id == first.id
    assert template.versions.count() == 2
    assert scores(dataset, metric) == {0.11}


def test_a_mapping_only_edit_keeps_the_v2_pin(auth_client, world):
    dataset, template, _first, second, metric = world
    pin(metric, second)
    mapping = {"output": dataset.column_order[1]}

    # What the SDK sends to correct a mapping.
    edit(
        auth_client,
        dataset,
        metric,
        name=metric.name,
        template_id=str(template.id),
        config={"mapping": mapping},
    )

    assert metric.pinned_version_id == second.id
    assert metric.config["mapping"] == mapping
    assert template.versions.count() == 2
    assert scores(dataset, metric) == {0.88}


def test_the_editors_full_payload_for_a_picked_version_makes_no_new_one(
    auth_client, world
):
    dataset, template, _first, second, metric = world
    EvalTemplateVersion.objects.filter(pk=second.pk).update(criteria="Scores a row")

    edit(
        auth_client,
        dataset,
        metric,
        name=metric.name,
        template_id=str(template.id),
        model="turing_large",
        error_localizer=False,
        pinned_version_id=str(second.id),
        config={
            "mapping": {"output": dataset.column_order[0]},
            # A code evaluator's editor sends an empty prompt beside the code.
            "config": {
                **second.config_snapshot,
                "code": V2,
                "language": "python",
                "rule_prompt": "",
                "messages": [{"role": "system", "content": ""}],
                "template_format": "mustache",
                "output": "score",
            },
            "run_config": {
                "agent_mode": "agent",
                "check_internet": False,
                "error_localizer_enabled": False,
                "pass_threshold": 0.5,
                "data_injection": {"variables_only": True},
            },
        },
    )

    assert metric.pinned_version_id == second.id
    assert template.versions.count() == 2
    assert scores(dataset, metric) == {0.88}


def test_a_threshold_and_name_edit_keeps_the_pin(auth_client, world):
    dataset, template, _first, second, metric = world
    pin(metric, second)

    edit(
        auth_client,
        dataset,
        metric,
        name="renamed_score",
        config={
            "mapping": {"output": dataset.column_order[0]},
            "run_config": {"pass_threshold": 0.7},
        },
    )

    assert (metric.name, metric.pinned_version_id) == ("renamed_score", second.id)
    assert metric.config["run_config"]["pass_threshold"] == 0.7
    assert template.versions.count() == 2


def test_changed_code_on_a_picked_version_is_saved_as_a_new_version_of_it(
    auth_client, world
):
    dataset, template, _first, second, metric = world
    EvalTemplateVersion.objects.filter(pk=second.pk).update(pass_threshold=0.8)

    edit(
        auth_client,
        dataset,
        metric,
        pinned_version_id=str(second.id),
        config={
            "mapping": {"output": dataset.column_order[0]},
            "config": {"code": V2.replace("0.88", "0.77")},
        },
    )

    assert metric.pinned_version_id not in (None, second.id)
    assert template.versions.count() == 3
    # The rest of the new version is the picked one's, not the template's.
    assert metric.pinned_version.pass_threshold == 0.8
    assert scores(dataset, metric) == {0.77}


def test_following_the_default_again_makes_no_version(auth_client, world):
    dataset, template, _first, second, metric = world
    make_default(template, second)

    edit(auth_client, dataset, metric, pinned_version_id=None)

    assert metric.pinned_version_id is None
    assert template.versions.count() == 2


def test_a_picked_prompt_version_is_kept_however_its_prompt_is_sent(
    auth_client, world, organization, workspace, user
):
    """An LLM version saved with its prompt only in ``criteria``, as older ones are."""
    dataset = world[0]
    template = EvalTemplate.no_workspace_objects.create(
        name="prompt_eval",
        owner="user",
        eval_type="llm",
        organization=organization,
        workspace=workspace,
        criteria="Judge {{output}} strictly",
        config={"eval_type_id": "CustomPromptEvaluator", "custom_eval": True},
    )
    first, second = (
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            criteria=prompt,
            config_snapshot=template.config,
            prompt_messages=[{"role": "system", "content": prompt}],
            organization=organization,
            workspace=workspace,
            make_default=default,
        )
        for prompt, default in (
            ("Judge {{output}} strictly", True),
            ("Judge {{output}} kindly", False),
        )
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name="prompt_score",
        template=template,
        pinned_version=first,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        user=user,
        config={"mapping": {"output": dataset.column_order[0]}},
    )

    def pick(prompt):
        return edit(
            auth_client,
            dataset,
            metric,
            run=False,
            pinned_version_id=str(second.id),
            config={
                "mapping": {"output": dataset.column_order[0]},
                "config": {
                    "rule_prompt": prompt,
                    "messages": [{"id": "1", "role": "system", "content": prompt}],
                },
            },
        )

    assert pick("Judge {{output}} kindly").pinned_version_id == second.id
    assert template.versions.count() == 2

    edited = pick("Judge {{output}} by its tone")
    assert template.versions.count() == 3
    assert edited.pinned_version.criteria == "Judge {{output}} by its tone"
