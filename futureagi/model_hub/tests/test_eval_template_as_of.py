import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)

pytestmark = pytest.mark.django_db


def _set_default_url(template_id, version_id):
    return f"/model-hub/eval-templates/{template_id}/versions/{version_id}/set-default/"


@pytest.fixture
def user_template(organization, workspace, user):
    return EvalTemplate.no_workspace_objects.create(
        name="versioned-eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        eval_tags=["llm"],
        criteria="Check {{response}}",
        model="turing_large",
        visible_ui=True,
    )


def _make_uem(organization, workspace, template, config=None):
    ds = Dataset.no_workspace_objects.create(
        name="test-ds",
        organization=organization,
        workspace=workspace,
    )
    return UserEvalMetric.objects.create(
        name="test-binding",
        template=template,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config=config or {},
    )


def test_every_template_field_is_held_by_the_version_or_placed():
    from model_hub.services.eval_template_as_of import (
        FIELDS_HELD_BY_THE_VERSION,
        FIELDS_NOT_HELD_BY_THE_VERSION,
    )

    concrete_names = {f.name for f in EvalTemplate._meta.concrete_fields}
    held = set(FIELDS_HELD_BY_THE_VERSION)
    not_held = set(FIELDS_NOT_HELD_BY_THE_VERSION)

    assert held & not_held == set()
    assert held | not_held == concrete_names

    for name, reason in FIELDS_NOT_HELD_BY_THE_VERSION.items():
        assert isinstance(reason, str) and reason.strip(), f"empty reason for {name}"
    for name, where in FIELDS_HELD_BY_THE_VERSION.items():
        assert isinstance(where, str) and where.strip(), f"empty location for {name}"

    assert "read from the row on purpose" in FIELDS_NOT_HELD_BY_THE_VERSION["owner"]
    assert "read from the row on purpose" in FIELDS_NOT_HELD_BY_THE_VERSION["name"]


def test_create_version_captures_choices_and_multi_choice(
    organization, workspace, user
):
    template = EvalTemplate.no_workspace_objects.create(
        name="choices-capture-eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "choices"},
        criteria="Pick {{response}}",
        model="turing_large",
        choices=["Yes", "No"],
        multi_choice=True,
    )
    version = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=template.config,
        criteria=template.criteria,
        model=template.model,
        user=user,
        organization=organization,
        workspace=workspace,
    )
    assert version.choices == ["Yes", "No"]
    assert version.multi_choice is True

    template.choices.append("Maybe")
    assert version.choices == ["Yes", "No"]
    version.refresh_from_db()
    assert version.choices == ["Yes", "No"]

    dict_choices = {"Yes": "the agent confirmed", "No": "it didn't"}
    dict_template = EvalTemplate.no_workspace_objects.create(
        name="choices-dict-capture-eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "choices"},
        criteria="Pick {{response}}",
        model="turing_large",
        choices=dict(dict_choices),
        multi_choice=False,
    )
    dict_version = EvalTemplateVersion.objects.create_version(
        eval_template=dict_template,
        config_snapshot=dict_template.config,
        criteria=dict_template.criteria,
        model=dict_template.model,
        user=user,
        organization=organization,
        workspace=workspace,
    )
    assert dict_version.choices == dict_choices
    assert dict_version.multi_choice is False

    dict_template.choices["Maybe"] = "unclear"
    assert dict_version.choices == dict_choices

    explicit_none = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=template.config,
        criteria=template.criteria,
        model=template.model,
        user=user,
        organization=organization,
        workspace=workspace,
        choices=None,
        multi_choice=None,
    )
    explicit_none.refresh_from_db()
    assert explicit_none.choices is None
    assert explicit_none.multi_choice is None


def test_set_default_restores_choices_and_multi_choice(
    auth_client, user_template, user, organization, workspace
):
    user_template.choices = ["A", "B"]
    user_template.multi_choice = False
    user_template.save()
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=user_template,
        config_snapshot=user_template.config,
        criteria=user_template.criteria,
        model=user_template.model,
        user=user,
        organization=organization,
        workspace=workspace,
    )

    user_template.choices = ["C"]
    user_template.multi_choice = True
    user_template.save()
    v2 = EvalTemplateVersion.objects.create_version(
        eval_template=user_template,
        config_snapshot=user_template.config,
        criteria=user_template.criteria,
        model=user_template.model,
        user=user,
        organization=organization,
        workspace=workspace,
    )

    resp = auth_client.put(_set_default_url(user_template.id, v1.id), {}, format="json")
    assert resp.status_code == 200, resp.data

    user_template.refresh_from_db()
    assert user_template.choices == ["A", "B"]
    assert user_template.multi_choice is False

    # A version whose two columns are NULL keeps the row's current values.
    user_template.choices = ["X", "Y"]
    user_template.multi_choice = True
    user_template.save()
    EvalTemplateVersion.objects.filter(id=v2.id).update(
        choices=None,
        multi_choice=None,
    )

    resp_null = auth_client.put(
        _set_default_url(user_template.id, v2.id), {}, format="json"
    )
    assert resp_null.status_code == 200, resp_null.data

    user_template.refresh_from_db()
    assert user_template.choices == ["X", "Y"]
    assert user_template.multi_choice is True


def test_a_template_as_of_a_version_cannot_be_saved(organization, workspace, user):
    from model_hub.services.eval_template_as_of import (
        GRADED_FIELDS,
        TemplateCopyNotSaveable,
        template_as_of_version,
    )

    row = EvalTemplate.no_workspace_objects.create(
        name="unsaveable-copy-eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "choices", "custom": "row"},
        criteria="Row criteria {{response}}",
        model="turing_large",
        choices=["Yes", "No"],
        choice_scores={"Yes": 1.0, "No": 0.0},
        multi_choice=False,
        pass_threshold=0.5,
        output_type_normalized="deterministic",
    )
    version = EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot={"output": "choices", "custom": "version"},
        criteria="Version criteria {{response}}",
        model="turing_flash",
        user=user,
        organization=organization,
        workspace=workspace,
        choices=["A", "B"],
        choice_scores={"A": 1.0, "B": 0.0},
        multi_choice=True,
        pass_threshold=0.8,
        output_type_normalized="deterministic",
    )

    row.refresh_from_db()
    before_updated_at = row.updated_at
    before_graded = {field: getattr(row, field) for field in GRADED_FIELDS}

    as_of = template_as_of_version(row, version)

    with pytest.raises(TemplateCopyNotSaveable):
        as_of.save()
    with pytest.raises(TemplateCopyNotSaveable):
        as_of.delete()

    as_of.config["x"] = 1
    as_of.choices.append("C")
    as_of.choice_scores["C"] = 0.5
    assert "x" not in row.config
    assert "x" not in version.config_snapshot
    assert "C" not in row.choices
    assert "C" not in version.choices
    assert "C" not in row.choice_scores
    assert "C" not in version.choice_scores

    fresh = EvalTemplate.all_objects.get(id=row.id)
    assert fresh.updated_at == before_updated_at
    for field in GRADED_FIELDS:
        assert getattr(fresh, field) == before_graded[field]

    # Version=None also returns an unsaveable, mutation-isolated copy of the row.
    as_of_none = template_as_of_version(row, None)
    with pytest.raises(TemplateCopyNotSaveable):
        as_of_none.save()
    with pytest.raises(TemplateCopyNotSaveable):
        as_of_none.delete()
    as_of_none.config["y"] = 2
    assert "y" not in row.config


@pytest.mark.parametrize(
    ("version_override", "field_name", "expected_from"),
    [
        ({"config_snapshot": {}}, "config", "blank_dict"),
        ({"criteria": ""}, "criteria", "blank_str"),
        ({"model": ""}, "model", "row"),
        ({"output_type_normalized": None}, "output_type_normalized", "row"),
        ({"pass_threshold": None}, "pass_threshold", "row"),
        ({"choice_scores": None}, "choice_scores", "row"),
        ({"error_localizer_enabled": None}, "error_localizer_enabled", "row"),
        ({"eval_tags": None}, "eval_tags", "row"),
        ({"choices": None}, "choices", "row"),
        ({"multi_choice": None}, "multi_choice", "row"),
    ],
)
def test_empty_fields_of_a_version_do_what_set_default_does(
    organization, workspace, user, version_override, field_name, expected_from
):
    from model_hub.services.eval_template_as_of import template_as_of_version

    row = EvalTemplate.no_workspace_objects.create(
        name=f"empty-field-{field_name}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "choices", "row_only": True},
        criteria="Row criteria {{response}}",
        model="turing_large",
        output_type_normalized="deterministic",
        pass_threshold=0.75,
        choice_scores={"Yes": 1.0, "No": 0.0},
        error_localizer_enabled=True,
        eval_tags=["tag-a", "tag-b"],
        choices=["Yes", "No"],
        multi_choice=True,
    )
    version_kwargs = {
        "eval_template": row,
        "config_snapshot": {"output": "Pass/Fail"},
        "criteria": "Version criteria {{response}}",
        "model": "turing_flash",
        "user": user,
        "organization": organization,
        "workspace": workspace,
        "output_type_normalized": "pass_fail",
        "pass_threshold": 0.25,
        "choice_scores": {"A": 1.0},
        "error_localizer_enabled": False,
        "eval_tags": ["v-tag"],
        "choices": ["A"],
        "multi_choice": False,
    }
    version_kwargs.update(version_override)
    version = EvalTemplateVersion.objects.create_version(**version_kwargs)

    as_of = template_as_of_version(row, version)

    if expected_from == "blank_dict":
        assert as_of.config == {}
    elif expected_from == "blank_str":
        assert as_of.criteria == ""
    else:
        assert getattr(as_of, field_name) == getattr(row, field_name)


def test_template_as_of_version_matches_set_default_on_graded_fields(
    auth_client, organization, workspace, user
):
    from model_hub.services.eval_template_as_of import (
        GRADED_FIELDS,
        template_as_of_version,
    )

    row = EvalTemplate.no_workspace_objects.create(
        name="as-of-matches-set-default",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={"output": "Pass/Fail", "eval_type_id": "CustomPromptEvaluator"},
        criteria="Row criteria {{response}}",
        model="turing_large",
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
        choice_scores=None,
        choices=["Old"],
        multi_choice=False,
    )
    version = EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot={
            "output": "choices",
            "eval_type_id": "AgentEvaluator",
            "rule_prompt": "Version criteria {{response}}",
        },
        criteria="Version criteria {{response}}",
        model="turing_flash",
        user=user,
        organization=organization,
        workspace=workspace,
        output_type_normalized="deterministic",
        pass_threshold=0.7,
        choice_scores={"Yes": 1.0, "No": 0.0},
        choices=["Yes", "No"],
        multi_choice=True,
    )

    as_of = template_as_of_version(row, version)

    resp = auth_client.put(_set_default_url(row.id, version.id), {}, format="json")
    assert resp.status_code == 200, resp.data

    row.refresh_from_db()
    for field in GRADED_FIELDS:
        assert getattr(as_of, field) == getattr(row, field), f"mismatch on {field}"


def test_a_column_edit_is_the_one_place_that_does_not_give_the_row_back(
    organization, workspace, user, user_template
):
    from model_hub.services.eval_template_as_of import (
        counts_as_differing,
        differing_graded_fields,
    )
    from model_hub.services.eval_version_pinning import maybe_pin_new_version

    uem = _make_uem(organization, workspace, user_template)
    maybe_pin_new_version(
        uem,
        {"config": {"config": {"system_prompt": "edited"}}},
        user=user,
        organization=organization,
        workspace=workspace,
    )

    assert uem.pinned_version is not None
    diffs = differing_graded_fields(user_template, uem.pinned_version)
    assert counts_as_differing(diffs) is True
    assert "config" in diffs


@pytest.mark.parametrize(
    "kind", ["create_composite", "update_composite", "column_edit"]
)
def test_a_composite_as_of_any_version_is_its_row(
    auth_client, organization, workspace, user, kind
):
    from model_hub.services.eval_template_as_of import (
        GRADED_FIELDS,
        TemplateCopyNotSaveable,
        differing_graded_fields,
        template_as_of_version,
    )
    from model_hub.services.eval_version_pinning import maybe_pin_new_version

    child_1 = EvalTemplate.no_workspace_objects.create(
        name=f"comp-child-one-{kind}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        eval_tags=["llm"],
        visible_ui=True,
    )
    child_2 = EvalTemplate.no_workspace_objects.create(
        name=f"comp-child-two-{kind}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        eval_tags=["llm"],
        visible_ui=True,
    )

    create_resp = auth_client.post(
        "/model-hub/eval-templates/create-composite/",
        {
            "name": f"composite-{kind}",
            "description": "Initial composite",
            "child_template_ids": [str(child_1.id), str(child_2.id)],
        },
        format="json",
    )
    assert create_resp.status_code == 200, create_resp.data
    composite_id = create_resp.data["result"]["id"]

    live_qs = EvalTemplateVersion.objects.filter(
        eval_template_id=composite_id, deleted=False
    )
    assert live_qs.count() == 1

    if kind == "create_composite":
        version = live_qs.order_by("-version_number").first()
    elif kind == "update_composite":
        before_count = live_qs.count()
        patch_resp = auth_client.patch(
            f"/model-hub/eval-templates/{composite_id}/composite/",
            {
                "description": "Updated composite",
                "child_weights": {str(child_1.id): 2.0, str(child_2.id): 0.5},
            },
            format="json",
        )
        assert patch_resp.status_code == 200, patch_resp.data
        assert live_qs.count() == before_count + 1
        version = live_qs.order_by("-version_number").first()
    else:
        before_count = live_qs.count()
        composite_row = EvalTemplate.all_objects.get(id=composite_id)
        uem = _make_uem(organization, workspace, composite_row)
        maybe_pin_new_version(
            uem,
            {"composite_weight_overrides": {str(child_1.id): 0.7}},
            user=user,
            organization=organization,
            workspace=workspace,
        )
        assert live_qs.count() == before_count + 1
        version = uem.pinned_version

    assert version is not None
    row = EvalTemplate.all_objects.get(id=composite_id)
    assert version.config_snapshot != row.config

    as_of = template_as_of_version(row, version)
    for field in GRADED_FIELDS:
        assert getattr(as_of, field) == getattr(row, field), f"mismatch on {field}"
    assert as_of.config == row.config
    assert differing_graded_fields(row, version) == []

    with pytest.raises(TemplateCopyNotSaveable):
        as_of.save()
    with pytest.raises(TemplateCopyNotSaveable):
        as_of.delete()
