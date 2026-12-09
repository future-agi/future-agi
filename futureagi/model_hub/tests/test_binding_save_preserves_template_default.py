"""Saving a binding's settings changes only that binding, not the template default.

When a dataset eval binding saves edited settings without selecting an existing
version, ``maybe_pin_new_version`` creates a new ``EvalTemplateVersion`` and
pins that binding to it. The template's existing default version must remain
unchanged so other bindings of the same template keep their old version.
"""

from __future__ import annotations

import uuid
from copy import deepcopy
from types import SimpleNamespace

import pytest

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.services.eval_version_pinning import maybe_pin_new_version
from model_hub.tests.network_isolation import no_external_lookups  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("no_external_lookups")]

ORIGINAL_PROMPT = "Judge whether {{output}} answers the question."
EDITED_PROMPT_A = "Judge whether {{output}} is concise and polite."
EDITED_PROMPT_B = "Judge whether {{output}} includes supporting facts."


def _base_template_config(prompt=ORIGINAL_PROMPT, model="gpt-4o-mini"):
    return {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "Pass/Fail",
        "required_keys": ["output"],
        "rule_prompt": prompt,
        "model": model,
    }


def _binding_config(column_id, prompt=ORIGINAL_PROMPT, model="gpt-4o-mini"):
    return {
        "mapping": {"output": str(column_id)},
        "config": _base_template_config(prompt=prompt, model=model),
        "run_config": {
            "model": model,
            "pass_threshold": 0.5,
        },
    }


def _make_dataset_and_column(organization, workspace, label):
    dataset = Dataset.no_workspace_objects.create(
        name=f"{label}-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    column = Column.no_workspace_objects.create(
        name="output",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    return dataset, column


@pytest.fixture
def shared_template_bindings(user, organization, workspace):
    """A template with default V1 and three bindings sharing it."""
    config = _base_template_config()
    template = EvalTemplate.no_workspace_objects.create(
        name=f"binding-default-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        criteria=ORIGINAL_PROMPT,
        model="gpt-4o-mini",
        config=deepcopy(config),
        visible_ui=True,
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=deepcopy(config),
        criteria=ORIGINAL_PROMPT,
        model="gpt-4o-mini",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    dataset_a, col_a = _make_dataset_and_column(organization, workspace, "binding-ds-a")
    dataset_b, col_b = _make_dataset_and_column(organization, workspace, "binding-ds-b")

    binding_a = UserEvalMetric.objects.create(
        name="binding-a",
        organization=organization,
        workspace=workspace,
        dataset=dataset_a,
        template=template,
        pinned_version=None,
        config=_binding_config(col_a.id),
        status=StatusType.INACTIVE.value,
        user=user,
        model="gpt-4o-mini",
    )
    binding_b = UserEvalMetric.objects.create(
        name="binding-b",
        organization=organization,
        workspace=workspace,
        dataset=dataset_a,
        template=template,
        pinned_version=None,
        config=_binding_config(col_a.id),
        status=StatusType.INACTIVE.value,
        user=user,
        model="gpt-4o-mini",
    )
    binding_other_dataset = UserEvalMetric.objects.create(
        name="binding-other-dataset",
        organization=organization,
        workspace=workspace,
        dataset=dataset_b,
        template=template,
        pinned_version=None,
        config=_binding_config(col_b.id),
        status=StatusType.INACTIVE.value,
        user=user,
        model="gpt-4o-mini",
    )

    return SimpleNamespace(
        template=template,
        v1=v1,
        dataset_a=dataset_a,
        col_a=col_a,
        dataset_b=dataset_b,
        col_b=col_b,
        binding_a=binding_a,
        binding_b=binding_b,
        binding_other_dataset=binding_other_dataset,
    )


def _eval_list_by_id(client, dataset):
    response = client.get(
        f"/model-hub/develops/{dataset.id}/get_evals_list/",
        {"eval_type": "user"},
    )
    assert response.status_code == 200, response.content
    return {row["id"]: row for row in response.json()["result"]["evals"]}


def _edit_binding(client, binding, column_id, prompt):
    payload = {
        "name": binding.name,
        "template_id": str(binding.template_id),
        "model": "gpt-4o-mini",
        "error_localizer": False,
        "run": False,
        "config": _binding_config(column_id, prompt=prompt),
    }
    response = client.post(
        f"/model-hub/develops/{binding.dataset_id}/edit_and_run_user_eval/{binding.id}/",
        payload,
        format="json",
    )
    assert response.status_code == 200, response.content
    binding.refresh_from_db()
    return response


def test_create_version_without_default_keeps_existing_default(
    shared_template_bindings, user, organization, workspace
):
    """create_version(..., set_default=False) preserves the active template default."""
    w = shared_template_bindings
    assert w.v1.is_default is True

    non_default = EvalTemplateVersion.objects.create_version(
        eval_template=w.template,
        config_snapshot=_base_template_config(prompt=EDITED_PROMPT_A),
        criteria=EDITED_PROMPT_A,
        model="gpt-4o-mini",
        user=user,
        organization=organization,
        workspace=workspace,
        set_default=False,
    )

    w.v1.refresh_from_db()
    non_default.refresh_from_db()
    assert non_default.version_number == 2
    assert non_default.is_default is False
    assert w.v1.is_default is True
    assert EvalTemplateVersion.objects.get_default(w.template) == w.v1

    # Standard template version creation still promotes the new version to default.
    promoted = EvalTemplateVersion.objects.create_version(
        eval_template=w.template,
        config_snapshot=_base_template_config(prompt=EDITED_PROMPT_B),
        criteria=EDITED_PROMPT_B,
        model="gpt-4o-mini",
        user=user,
        organization=organization,
        workspace=workspace,
    )

    w.v1.refresh_from_db()
    non_default.refresh_from_db()
    promoted.refresh_from_db()
    assert promoted.version_number == 3
    assert promoted.is_default is True
    assert w.v1.is_default is False
    assert non_default.is_default is False
    assert EvalTemplateVersion.objects.get_default(w.template) == promoted


@pytest.mark.parametrize("starting_state", ["unpinned", "pinned"])
def test_maybe_pin_new_version_preserves_template_default_for_other_binding(
    shared_template_bindings, user, organization, workspace, starting_state
):
    """Pinning edited settings on one binding keeps the template default for siblings."""
    w = shared_template_bindings
    if starting_state == "pinned":
        w.binding_a.pinned_version = w.v1
        w.binding_a.save(update_fields=["pinned_version"])

    assert EvalTemplateVersion.objects.get_default(w.template) == w.v1
    assert EvalTemplateVersion.objects.resolve_for_metric(w.binding_b) == w.v1

    maybe_pin_new_version(
        w.binding_a,
        {"config": _binding_config(w.col_a.id, prompt=EDITED_PROMPT_A)},
        user=user,
        organization=organization,
        workspace=workspace,
    )
    w.binding_a.save()

    w.v1.refresh_from_db()
    w.binding_a.refresh_from_db()
    w.binding_b.refresh_from_db()

    pinned = w.binding_a.pinned_version
    assert pinned is not None
    assert pinned.id != w.v1.id
    assert pinned.version_number == 2
    assert pinned.is_default is False
    assert pinned.config_snapshot["rule_prompt"] == EDITED_PROMPT_A

    assert w.v1.is_default is True
    assert EvalTemplateVersion.objects.get_default(w.template) == w.v1
    assert EvalTemplateVersion.objects.resolve_for_metric(w.binding_a) == pinned
    assert EvalTemplateVersion.objects.resolve_for_metric(w.binding_b) == w.v1
    assert w.binding_b.pinned_version_id is None


def test_saving_binding_settings_via_api_keeps_other_binding_on_old_version(
    auth_client, shared_template_bindings
):
    """After a binding save, another binding of the same template keeps its old version."""
    w = shared_template_bindings

    before_a = _eval_list_by_id(auth_client, w.dataset_a)
    assert before_a[str(w.binding_b.id)]["version"] == "v1"
    assert before_a[str(w.binding_b.id)]["version_number"] == 1
    assert before_a[str(w.binding_b.id)]["pinned_version_id"] is None

    _edit_binding(auth_client, w.binding_a, w.col_a.id, EDITED_PROMPT_A)

    w.v1.refresh_from_db()
    w.template.refresh_from_db()
    w.binding_b.refresh_from_db()
    w.binding_other_dataset.refresh_from_db()

    new_version = w.binding_a.pinned_version
    assert new_version is not None
    assert new_version.id != w.v1.id
    assert new_version.version_number == 2
    assert new_version.is_default is False
    assert new_version.config_snapshot["rule_prompt"] == EDITED_PROMPT_A

    assert w.v1.is_default is True
    assert EvalTemplateVersion.objects.get_default(w.template) == w.v1
    assert EvalTemplateVersion.objects.resolve_for_metric(w.binding_a) == new_version
    assert EvalTemplateVersion.objects.resolve_for_metric(w.binding_b) == w.v1
    assert (
        EvalTemplateVersion.objects.resolve_for_metric(w.binding_other_dataset) == w.v1
    )

    # Another binding on the same dataset keeps V1; only the edited binding moved to V2.
    after_a = _eval_list_by_id(auth_client, w.dataset_a)
    assert after_a[str(w.binding_a.id)]["version"] == "v2"
    assert after_a[str(w.binding_a.id)]["version_number"] == 2
    assert after_a[str(w.binding_a.id)]["pinned_version_id"] == str(new_version.id)
    assert after_a[str(w.binding_b.id)]["version"] == "v1"
    assert after_a[str(w.binding_b.id)]["version_number"] == 1
    assert after_a[str(w.binding_b.id)]["pinned_version_id"] is None

    # A binding of the same template on another dataset also keeps V1.
    after_b = _eval_list_by_id(auth_client, w.dataset_b)
    assert after_b[str(w.binding_other_dataset.id)]["version"] == "v1"
    assert after_b[str(w.binding_other_dataset.id)]["version_number"] == 1
    assert after_b[str(w.binding_other_dataset.id)]["pinned_version_id"] is None

    # The template detail and version list still report V1 as the template default.
    detail = auth_client.get(f"/model-hub/eval-templates/{w.template.id}/detail/")
    assert detail.status_code == 200, detail.content
    assert detail.json()["result"]["current_version"] == "V1"

    versions_response = auth_client.get(
        f"/model-hub/eval-templates/{w.template.id}/versions/"
    )
    assert versions_response.status_code == 200, versions_response.content
    by_number = {
        item["version_number"]: item
        for item in versions_response.json()["result"]["versions"]
    }
    assert by_number[1]["is_default"] is True
    assert by_number[2]["is_default"] is False

    # The live template definition itself was not overwritten.
    assert w.template.criteria == ORIGINAL_PROMPT
    assert w.template.config["rule_prompt"] == ORIGINAL_PROMPT


def test_repeated_binding_saves_keep_template_default_and_other_binding_unchanged(
    auth_client, shared_template_bindings
):
    """Saving a binding multiple times never shifts the template default or siblings."""
    w = shared_template_bindings

    _edit_binding(auth_client, w.binding_a, w.col_a.id, EDITED_PROMPT_A)
    first_pin = w.binding_a.pinned_version
    _edit_binding(auth_client, w.binding_a, w.col_a.id, EDITED_PROMPT_B)
    second_pin = w.binding_a.pinned_version

    w.v1.refresh_from_db()
    first_pin.refresh_from_db()
    second_pin.refresh_from_db()

    assert first_pin.version_number == 2
    assert second_pin.version_number == 3
    assert first_pin.is_default is False
    assert second_pin.is_default is False
    assert w.v1.is_default is True

    defaults = EvalTemplateVersion.objects.filter(
        eval_template=w.template, is_default=True, deleted=False
    )
    assert list(defaults) == [w.v1]
    assert EvalTemplateVersion.objects.get_default(w.template) == w.v1
    assert EvalTemplateVersion.objects.resolve_for_metric(w.binding_a) == second_pin
    assert EvalTemplateVersion.objects.resolve_for_metric(w.binding_b) == w.v1
