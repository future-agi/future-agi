import pytest
from django.db import transaction
from django.test import override_settings

from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)

pytestmark = pytest.mark.django_db

SETTING_NAME = "EVAL_BUILD_FROM_VERSION_ENABLED"


def _set_default_url(template_id, version_id):
    return f"/model-hub/eval-templates/{template_id}/versions/{version_id}/set-default/"


def _restore_url(template_id, version_id):
    return f"/model-hub/eval-templates/{template_id}/versions/{version_id}/restore/"


def _detail_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/detail/"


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


def test_nullable_snapshot_fields_allow_blank_on_eval_template():
    from model_hub.services.eval_template_as_of import VERSION_SNAPSHOT_FIELDS

    for snap in VERSION_SNAPSHOT_FIELDS:
        field = EvalTemplate._meta.get_field(snap.name)
        if field.null:
            assert field.blank is True, (
                f"EvalTemplate.{snap.name} is nullable and must allow blank=True"
            )


@pytest.mark.parametrize(
    ("field_name", "row_value", "empty_version_value"),
    [
        ("model", "turing_large", ""),
        ("output_type_normalized", "pass_fail", None),
        ("pass_threshold", 0.75, None),
        ("choice_scores", {"Yes": 1.0, "No": 0.0}, None),
        ("choices", ["Yes", "No"], None),
        ("multi_choice", True, None),
    ],
)
def test_empty_fields_count_as_versions_own_when_switch_on(
    auth_client,
    organization,
    workspace,
    user,
    field_name,
    row_value,
    empty_version_value,
):
    from model_hub.services.eval_template_as_of import (
        counts_as_differing,
        differing_graded_fields,
        template_as_of_version,
    )

    shared_config = {"output": "Pass/Fail"}
    shared_criteria = "Check {{response}}"
    row_kwargs = {
        "name": f"empty-own-{field_name}",
        "organization": organization,
        "workspace": workspace,
        "owner": OwnerChoices.USER.value,
        "config": dict(shared_config),
        "criteria": shared_criteria,
        "model": "turing_flash",
        "output_type_normalized": "percentage",
        "pass_threshold": 0.5,
        "choice_scores": {"A": 1.0},
        "choices": ["A"],
        "multi_choice": False,
        "visible_ui": True,
    }
    row_kwargs[field_name] = row_value
    row = EvalTemplate.no_workspace_objects.create(**row_kwargs)

    version_kwargs = {
        "eval_template": row,
        "config_snapshot": dict(shared_config),
        "criteria": shared_criteria,
        "model": row.model,
        "output_type_normalized": row.output_type_normalized,
        "pass_threshold": row.pass_threshold,
        "choice_scores": row.choice_scores,
        "choices": row.choices,
        "multi_choice": row.multi_choice,
        "user": user,
        "organization": organization,
        "workspace": workspace,
        "make_default": True,
    }
    version_kwargs[field_name] = empty_version_value
    version = EvalTemplateVersion.objects.create_version(**version_kwargs)

    with override_settings(**{SETTING_NAME: 1}):
        as_of = template_as_of_version(row, version)
        assert getattr(as_of, field_name) == empty_version_value

        diffs = differing_graded_fields(row, version)
        assert field_name in diffs
        assert counts_as_differing(diffs) is True

        resp = auth_client.get(_detail_url(row.id))
        assert resp.status_code == 200, resp.data
        assert resp.data["result"]["has_unsaved_changes"] is True


def test_set_default_clears_empty_version_fields_when_switch_on(
    auth_client, organization, workspace, user
):
    from model_hub.services.eval_template_as_of import differing_graded_fields

    shared_config = {"output": "Pass/Fail"}
    shared_criteria = "Check {{response}}"
    row = EvalTemplate.no_workspace_objects.create(
        name="set-default-clears-empty",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=dict(shared_config),
        criteria=shared_criteria,
        model="turing_large",
        output_type_normalized="deterministic",
        pass_threshold=0.75,
        choice_scores={"Yes": 1.0, "No": 0.0},
        choices=["Yes", "No"],
        multi_choice=True,
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot=dict(shared_config),
        criteria=shared_criteria,
        model="",
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=False,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot=dict(shared_config),
        criteria=shared_criteria,
        model=row.model,
        output_type_normalized=row.output_type_normalized,
        pass_threshold=row.pass_threshold,
        choice_scores=row.choice_scores,
        choices=row.choices,
        multi_choice=row.multi_choice,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    with override_settings(**{SETTING_NAME: 1}):
        resp = auth_client.put(_set_default_url(row.id, v1.id), {}, format="json")
        assert resp.status_code == 200, resp.data

        row.refresh_from_db()
        assert row.model == ""
        assert row.output_type_normalized is None
        assert row.pass_threshold is None
        assert row.choice_scores is None
        assert row.choices is None
        assert row.multi_choice is None
        assert differing_graded_fields(row, v1) == []

        detail_resp = auth_client.get(_detail_url(row.id))
        assert detail_resp.status_code == 200, detail_resp.data
        assert detail_resp.data["result"]["has_unsaved_changes"] is False


def test_restore_clears_empty_version_fields_when_switch_on(
    auth_client, organization, workspace, user
):
    from model_hub.services.eval_template_as_of import differing_graded_fields

    shared_config = {"output": "Pass/Fail"}
    shared_criteria = "Check {{response}}"
    row = EvalTemplate.no_workspace_objects.create(
        name="restore-clears-empty",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=dict(shared_config),
        criteria=shared_criteria,
        model="turing_large",
        output_type_normalized="deterministic",
        pass_threshold=0.75,
        choice_scores={"Yes": 1.0, "No": 0.0},
        choices=["Yes", "No"],
        multi_choice=True,
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot=dict(shared_config),
        criteria=shared_criteria,
        model="",
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=False,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot=dict(shared_config),
        criteria=shared_criteria,
        model=row.model,
        output_type_normalized=row.output_type_normalized,
        pass_threshold=row.pass_threshold,
        choice_scores=row.choice_scores,
        choices=row.choices,
        multi_choice=row.multi_choice,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    with override_settings(**{SETTING_NAME: 1}):
        resp = auth_client.post(_restore_url(row.id, v1.id), {}, format="json")
        assert resp.status_code == 200, resp.data

        v3 = EvalTemplateVersion.objects.get(id=resp.data["result"]["id"])
        assert v3.model == ""
        assert v3.output_type_normalized is None
        assert v3.pass_threshold is None
        assert v3.choice_scores is None
        assert v3.choices is None
        assert v3.multi_choice is None

        row.refresh_from_db()
        assert row.model == ""
        assert row.output_type_normalized is None
        assert row.pass_threshold is None
        assert row.choice_scores is None
        assert row.choices is None
        assert row.multi_choice is None
        assert differing_graded_fields(row, v3) == []

        detail_resp = auth_client.get(_detail_url(row.id))
        assert detail_resp.status_code == 200, detail_resp.data
        assert detail_resp.data["result"]["has_unsaved_changes"] is False


def test_column_only_draft_diff_over_empty_version_triggers_unsaved_and_version_save_when_switch_on(
    auth_client, organization, workspace, user
):
    from model_hub.views.separate_evals import _maybe_save_update_version

    shared_config = {"output": "Pass/Fail"}
    shared_criteria = "Check {{response}}"
    row = EvalTemplate.no_workspace_objects.create(
        name="col-only-draft-diff",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=dict(shared_config),
        criteria=shared_criteria,
        model="turing_large",
        visible_ui=True,
    )
    EvalTemplate.all_objects.filter(pk=row.pk).update(
        output_type_normalized=None,
        multi_choice=None,
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        model="",
    )
    row.refresh_from_db()

    EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot=dict(shared_config),
        criteria=shared_criteria,
        model="",
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    EvalTemplate.all_objects.filter(pk=row.pk).update(
        output_type_normalized="pass_fail",
        multi_choice=True,
    )
    row.refresh_from_db()

    with override_settings(**{SETTING_NAME: 1}):
        detail_resp = auth_client.get(_detail_url(row.id))
        assert detail_resp.status_code == 200, detail_resp.data
        assert detail_resp.data["result"]["has_unsaved_changes"] is True

        with transaction.atomic():
            v2 = _maybe_save_update_version(
                row,
                user=user,
                request_touches_graded_input=True,
                publish=False,
                is_draft=False,
            )

    assert v2 is not None
    assert v2.version_number == 2
    assert v2.is_default is True
    assert v2.output_type_normalized == "pass_fail"
    assert v2.multi_choice is True


def test_alignment_and_drift_tools_on_legacy_hole_when_switch_on(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import (
        ALIGNMENT_PASS_SOURCE,
        run_alignment_pass,
    )
    from model_hub.services.eval_version_drift_report import build_report

    shared_config = {"output": "score"}
    shared_criteria = "Check {{response}}"
    row = EvalTemplate.no_workspace_objects.create(
        name="legacy-hole-switch-on",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=dict(shared_config),
        criteria=shared_criteria,
        model="turing_large",
        output_type_normalized="percentage",
        pass_threshold=0.8,
        choice_scores=None,
        choices=[],
        multi_choice=False,
        visible_ui=True,
    )
    v_pinned = EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot=dict(shared_config),
        criteria=shared_criteria,
        model="turing_large",
        output_type_normalized="percentage",
        pass_threshold=None,
        choice_scores=None,
        choices=[],
        multi_choice=False,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=False,
    )
    v_default = EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot=dict(shared_config),
        criteria=shared_criteria,
        model="turing_large",
        output_type_normalized="percentage",
        pass_threshold=None,
        choice_scores=None,
        choices=[],
        multi_choice=False,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )
    uem = _make_uem(organization, workspace, row)
    uem.pinned_version = v_pinned
    uem.save(update_fields=["pinned_version"])

    with override_settings(**{SETTING_NAME: 1}):
        report = build_report()
        sec1_items = [
            item
            for item in report["templates_differing_from_default"]["items"]
            if item["template_id"] == str(row.id)
        ]
        assert len(sec1_items) == 1
        assert "pass_threshold" in sec1_items[0]["fields"]

        sec6_items = [
            item
            for item in report["pins_that_differ_from_the_row"]["items"]
            if item["version_id"] == str(v_pinned.id)
        ]
        assert len(sec6_items) == 1
        assert "pass_threshold" in sec6_items[0]["fields"]

        pass_result = run_alignment_pass(write=True, template_id=str(row.id))

    assert pass_result["templates_aligned"]["count"] == 1
    new_default = EvalTemplateVersion.objects.get_default(row)
    assert new_default is not None
    assert new_default.id != v_default.id
    assert new_default.created_source == ALIGNMENT_PASS_SOURCE
    assert new_default.previous_default_version_id == v_default.id
    assert new_default.pass_threshold == 0.8

    v_default.refresh_from_db()
    v_pinned.refresh_from_db()
    assert v_default.pass_threshold == 0.8
    assert v_pinned.pass_threshold == 0.8


def test_empty_on_both_row_and_version_produces_zero_diff_when_switch_on(
    auth_client, organization, workspace, user
):
    from model_hub.services.eval_template_as_of import (
        counts_as_differing,
        differing_graded_fields,
    )

    shared_config = {"output": "Pass/Fail"}
    shared_criteria = "Check {{response}}"
    row = EvalTemplate.no_workspace_objects.create(
        name="both-empty-zero-diff",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=dict(shared_config),
        criteria=shared_criteria,
        model="",
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot=dict(shared_config),
        criteria=shared_criteria,
        model="",
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    with override_settings(**{SETTING_NAME: 1}):
        diffs = differing_graded_fields(row, v1)
        assert diffs == []
        assert counts_as_differing(diffs) is False

        resp = auth_client.get(_detail_url(row.id))
        assert resp.status_code == 200, resp.data
        assert resp.data["result"]["has_unsaved_changes"] is False


def test_eval_scoring_views_respects_version_none_pass_threshold(
    organization, workspace, user
):
    from model_hub.services.eval_template_as_of import COMPOSITE
    from model_hub.services.experiment_defaults import eval_scoring_views

    dataset = Dataset.no_workspace_objects.create(
        name="scoring-views-ds",
        organization=organization,
        workspace=workspace,
    )

    single_none = EvalTemplate.no_workspace_objects.create(
        name="scoring-view-single-none",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="single",
        config={"output": "Pass/Fail"},
        criteria="Check {{response}}",
        model="turing_large",
        pass_threshold=0.9,
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=single_none,
        config_snapshot={"output": "Pass/Fail"},
        criteria="Check {{response}}",
        model="turing_large",
        pass_threshold=None,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    single_set = EvalTemplate.no_workspace_objects.create(
        name="scoring-view-single-set",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="single",
        config={"output": "Pass/Fail"},
        criteria="Check {{response}}",
        model="turing_large",
        pass_threshold=0.9,
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=single_set,
        config_snapshot={"output": "Pass/Fail"},
        criteria="Check {{response}}",
        model="turing_large",
        pass_threshold=0.7,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    versionless = EvalTemplate.no_workspace_objects.create(
        name="scoring-view-versionless",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="single",
        config={"output": "Pass/Fail"},
        criteria="Check {{response}}",
        model="turing_large",
        pass_threshold=0.9,
        visible_ui=True,
    )

    composite = EvalTemplate.no_workspace_objects.create(
        name="scoring-view-composite",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type=COMPOSITE,
        config={"aggregation": "weighted_avg"},
        pass_threshold=0.9,
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=composite,
        config_snapshot={"children": []},
        criteria="",
        pass_threshold=None,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    uem_single_none = UserEvalMetric.objects.create(
        name="binding-single-none",
        template=single_none,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        config={},
    )
    uem_single_set = UserEvalMetric.objects.create(
        name="binding-single-set",
        template=single_set,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        config={},
    )
    uem_versionless = UserEvalMetric.objects.create(
        name="binding-versionless",
        template=versionless,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        config={},
    )
    uem_composite = UserEvalMetric.objects.create(
        name="binding-composite",
        template=composite,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        config={},
    )

    uems = [uem_single_none, uem_single_set, uem_versionless, uem_composite]
    with override_settings(**{SETTING_NAME: 1}):
        views_on = eval_scoring_views(uems)
    with override_settings(**{SETTING_NAME: 0}):
        views_off = eval_scoring_views(uems)

    assert views_on[uem_single_none.id]["pass_threshold"] == 0.5
    assert views_on[uem_single_set.id]["pass_threshold"] == 0.7
    assert views_on[uem_versionless.id]["pass_threshold"] == 0.9
    assert views_on[uem_composite.id]["pass_threshold"] == 0.9
    assert views_off[uem_single_none.id]["pass_threshold"] == 0.9
    assert views_off[uem_composite.id]["pass_threshold"] == 0.9
