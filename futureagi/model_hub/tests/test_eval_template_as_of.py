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
    user_template.config = {"output": "choices"}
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
        "config_snapshot": {"output": "choices", "version_only": True},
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


def _detail_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/detail/"


def _versions_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/versions/"


def _restore_url(template_id, version_id):
    return f"/model-hub/eval-templates/{template_id}/versions/{version_id}/restore/"


class _CapturingEvaluator:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


@pytest.mark.parametrize(
    "case",
    [
        "multi_choice_false_over_true",
        "multi_choice_true_over_false",
        "pass_threshold_0_8",
        "pass_threshold_0_0",
        "choice_scores_standard",
        "choice_scores_wide_range",
        "choices_list",
        "choices_dict",
        "error_localizer_false_over_true",
        "error_localizer_true_over_false",
        "model_gpt_4o",
        "model_short_legacy_raw",
        "deterministic_evaluator_multi_choice",
        "score_with_choice_scores_no_multi_choice_key",
        "legacy_choices_without_multi_choice_key",
        "non_null_column_precedence",
    ],
)
def test_apply_version_honours_config_snapshot_when_columns_are_null(
    auth_client, organization, workspace, user, case
):
    from model_hub.services.eval_template_as_of import (
        apply_version_to_template,
        differing_graded_fields,
        recover_version_field_from_config,
        resolve_version_model,
        resolve_version_snapshot_field,
        resolved_snapshot_values,
        template_as_of_version,
    )
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass
    from model_hub.views.separate_evals import _maybe_save_update_version

    if case == "multi_choice_false_over_true":
        cfg = {"output": "choices", "multi_choice": False}
        row = EvalTemplate.no_workspace_objects.create(
            name=f"cfg-fb-{case}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config=dict(cfg),
            criteria="Check {{response}}",
            model="turing_large",
            multi_choice=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=dict(cfg),
            criteria=row.criteria,
            model=row.model,
            user=user,
            organization=organization,
            workspace=workspace,
            multi_choice=None,
        )
        assert template_as_of_version(row, v1).multi_choice is False
        assert differing_graded_fields(row, v1) == ["multi_choice"]

        resp = auth_client.put(_set_default_url(row.id, v1.id), {}, format="json")
        assert resp.status_code == 200, resp.data
        row.refresh_from_db()
        assert row.multi_choice is False
        assert differing_graded_fields(row, v1) == []

    elif case == "multi_choice_true_over_false":
        cfg = {"output": "choices", "multi_choice": True}
        row = EvalTemplate.no_workspace_objects.create(
            name=f"cfg-fb-{case}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config=dict(cfg),
            criteria="Check {{response}}",
            model="turing_large",
            multi_choice=False,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=dict(cfg),
            criteria=row.criteria,
            model=row.model,
            user=user,
            organization=organization,
            workspace=workspace,
            multi_choice=None,
        )
        assert template_as_of_version(row, v1).multi_choice is True
        assert differing_graded_fields(row, v1) == ["multi_choice"]

        resp = auth_client.put(_set_default_url(row.id, v1.id), {}, format="json")
        assert resp.status_code == 200, resp.data
        row.refresh_from_db()
        assert row.multi_choice is True
        assert differing_graded_fields(row, v1) == []

    elif case in ("pass_threshold_0_8", "pass_threshold_0_0"):
        expected = 0.8 if case == "pass_threshold_0_8" else 0.0
        cfg = {"output": "choices", "pass_threshold": expected}
        row = EvalTemplate.no_workspace_objects.create(
            name=f"cfg-fb-{case}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config=dict(cfg),
            criteria="Check {{response}}",
            model="turing_large",
            pass_threshold=0.3,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=dict(cfg),
            criteria=row.criteria,
            model=row.model,
            user=user,
            organization=organization,
            workspace=workspace,
            pass_threshold=None,
        )
        assert template_as_of_version(row, v1).pass_threshold == expected
        fields = apply_version_to_template(row, v1)
        assert "pass_threshold" in fields
        row.save(update_fields=fields)
        row.refresh_from_db()
        assert row.pass_threshold == expected

    elif case in ("choice_scores_standard", "choice_scores_wide_range"):
        expected = (
            {"Yes": 1.0, "No": 0.0}
            if case == "choice_scores_standard"
            else {"High": 10.0, "Low": 0.0}
        )
        cfg = {"output": "choices", "choice_scores": dict(expected)}
        row = EvalTemplate.no_workspace_objects.create(
            name=f"cfg-fb-{case}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "choices"},
            criteria="Check {{response}}",
            model="turing_large",
            choice_scores={"X": 1.0},
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=cfg,
            criteria=row.criteria,
            model=row.model,
            user=user,
            organization=organization,
            workspace=workspace,
            choice_scores=None,
        )
        assert template_as_of_version(row, v1).choice_scores == expected
        fields = apply_version_to_template(row, v1)
        assert "choice_scores" in fields
        assert row.choice_scores == expected
        row.choice_scores["Mutated"] = 0.5
        assert "Mutated" not in v1.config_snapshot["choice_scores"]
        assert "Mutated" not in row.config["choice_scores"]

    elif case in ("choices_list", "choices_dict"):
        expected = ["Yes", "No"] if case == "choices_list" else {"Yes": "ok"}
        cfg = {"output": "choices", "choices": expected}
        row = EvalTemplate.no_workspace_objects.create(
            name=f"cfg-fb-{case}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "choices"},
            criteria="Check {{response}}",
            model="turing_large",
            choices=["X"],
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=cfg,
            criteria=row.criteria,
            model=row.model,
            user=user,
            organization=organization,
            workspace=workspace,
            choices=None,
        )
        assert template_as_of_version(row, v1).choices == expected
        fields = apply_version_to_template(row, v1)
        assert "choices" in fields
        assert row.choices == expected
        if isinstance(row.choices, list):
            row.choices.append("Maybe")
            assert "Maybe" not in v1.config_snapshot["choices"]
            assert "Maybe" not in row.config["choices"]
        else:
            row.choices["Maybe"] = "unclear"
            assert "Maybe" not in v1.config_snapshot["choices"]
            assert "Maybe" not in row.config["choices"]

    elif case in ("error_localizer_false_over_true", "error_localizer_true_over_false"):
        row_initial = case == "error_localizer_false_over_true"
        expected = not row_initial
        cfg = {"output": "choices", "error_localizer_enabled": expected}
        row = EvalTemplate.no_workspace_objects.create(
            name=f"cfg-fb-{case}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config=dict(cfg),
            criteria="Check {{response}}",
            model="turing_large",
            error_localizer_enabled=row_initial,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=dict(cfg),
            criteria=row.criteria,
            model=row.model,
            user=user,
            organization=organization,
            workspace=workspace,
            error_localizer_enabled=None,
        )
        assert template_as_of_version(row, v1).error_localizer_enabled is expected
        fields = apply_version_to_template(row, v1)
        assert "error_localizer_enabled" in fields
        row.save(update_fields=fields)
        row.refresh_from_db()
        assert row.error_localizer_enabled is expected

    elif case == "model_gpt_4o":
        cfg = {"output": "choices", "model": "gpt-4o"}
        row = EvalTemplate.no_workspace_objects.create(
            name=f"cfg-fb-{case}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config=dict(cfg),
            criteria="Check {{response}}",
            model="turing_large",
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=dict(cfg),
            criteria=row.criteria,
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        assert template_as_of_version(row, v1).model == "gpt-4o"
        fields = apply_version_to_template(row, v1)
        assert "model" in fields
        row.save(update_fields=fields)
        row.refresh_from_db()
        assert row.model == "gpt-4o"

    elif case == "model_short_legacy_raw":
        cfg = {"output": "choices", "model": "small"}
        row = EvalTemplate.no_workspace_objects.create(
            name=f"cfg-fb-{case}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config=dict(cfg),
            criteria="Check {{response}}",
            model="small",
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=dict(cfg),
            criteria=row.criteria,
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        assert differing_graded_fields(row, v1) == []
        row.model = "turing_small"
        assert differing_graded_fields(row, v1) == []
        row.model = "turing_large"
        fields = apply_version_to_template(row, v1)
        assert "model" in fields
        assert row.model == "small"
        row.save(update_fields=fields)
        row.refresh_from_db()
        assert row.model == "small"
        assert differing_graded_fields(row, v1) == []
        assert (
            _maybe_save_update_version(
                row, user=user, request_touches_graded_input=True
            )
            is None
        )
        res = run_alignment_pass(write=True, template_id=str(row.id))
        assert res["templates_aligned"]["count"] == 0
        v1.refresh_from_db()
        assert v1.model == "small"

    elif case == "deterministic_evaluator_multi_choice":
        cfg = {"eval_type_id": "DeterministicEvaluator", "output": "Pass/Fail"}
        row = EvalTemplate.no_workspace_objects.create(
            name=f"cfg-fb-{case}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config=dict(cfg),
            criteria="Check {{response}}",
            model="turing_large",
            multi_choice=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=dict(cfg),
            criteria=row.criteria,
            model=row.model,
            user=user,
            organization=organization,
            workspace=workspace,
            multi_choice=None,
        )
        assert recover_version_field_from_config(v1, "multi_choice") == (False, None)
        assert resolve_version_snapshot_field(v1, "multi_choice") is None
        fields = apply_version_to_template(row, v1)
        assert "multi_choice" not in fields
        assert row.multi_choice is True

    elif case == "score_with_choice_scores_no_multi_choice_key":
        cfg = {
            "output": "score",
            "choice_scores": {"Yes": 1.0, "No": 0.0},
        }
        row = EvalTemplate.no_workspace_objects.create(
            name=f"cfg-fb-{case}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config=dict(cfg),
            criteria="Check {{response}}",
            model="turing_large",
            choice_scores={"Yes": 1.0, "No": 0.0},
            multi_choice=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=dict(cfg),
            criteria=row.criteria,
            model=row.model,
            user=user,
            organization=organization,
            workspace=workspace,
            choice_scores={"Yes": 1.0, "No": 0.0},
            multi_choice=None,
            make_default=True,
        )
        assert recover_version_field_from_config(v1, "multi_choice") == (False, None)
        assert resolve_version_snapshot_field(v1, "multi_choice") is None
        fields = apply_version_to_template(row, v1)
        assert "multi_choice" not in fields
        assert row.multi_choice is True

        res = run_alignment_pass(write=True, template_id=str(row.id))
        assert res["templates_aligned"]["count"] == 0
        v1.refresh_from_db()
        assert v1.multi_choice is True

        v_false = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=dict(cfg),
            criteria=row.criteria,
            model=row.model,
            user=user,
            organization=organization,
            workspace=workspace,
            choice_scores={"Yes": 1.0, "No": 0.0},
            multi_choice=False,
        )
        assert differing_graded_fields(row, v_false) == ["multi_choice"]

    elif case == "legacy_choices_without_multi_choice_key":
        cfg = {"output": "choices", "choices": ["A", "B"]}
        row = EvalTemplate.no_workspace_objects.create(
            name=f"cfg-fb-{case}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config=dict(cfg),
            criteria="Check {{response}}",
            model="turing_large",
            multi_choice=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=dict(cfg),
            criteria=row.criteria,
            model=row.model,
            user=user,
            organization=organization,
            workspace=workspace,
            multi_choice=None,
        )
        assert recover_version_field_from_config(v1, "multi_choice") == (False, None)
        assert resolve_version_snapshot_field(v1, "multi_choice") is None
        fields = apply_version_to_template(row, v1)
        assert "multi_choice" not in fields
        assert row.multi_choice is True

    elif case == "non_null_column_precedence":
        conflicting_cfg = {
            "output": "choices",
            "multi_choice": True,
            "pass_threshold": 0.9,
            "choices": ["Yes", "No"],
            "choice_scores": {"Yes": 1.0, "No": 0.0},
            "error_localizer_enabled": True,
            "model": "gpt-4o",
        }
        row = EvalTemplate.no_workspace_objects.create(
            name=f"cfg-fb-{case}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "choices"},
            criteria="Check {{response}}",
            model="turing_large",
            multi_choice=True,
            pass_threshold=0.9,
            choices=["Old"],
            choice_scores={"Old": 1.0},
            error_localizer_enabled=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=conflicting_cfg,
            criteria=row.criteria,
            model="turing_small",
            user=user,
            organization=organization,
            workspace=workspace,
            multi_choice=False,
            pass_threshold=0.0,
            choices=[],
            choice_scores={},
            error_localizer_enabled=False,
        )
        assert resolve_version_model(v1) == "turing_small"
        resolved = resolved_snapshot_values(v1)
        assert resolved["multi_choice"] is False
        assert resolved["pass_threshold"] == 0.0
        assert resolved["choices"] == []
        assert resolved["choice_scores"] == {}
        assert resolved["error_localizer_enabled"] is False

        fields = apply_version_to_template(row, v1)
        row.save(update_fields=fields)
        row.refresh_from_db()
        assert row.model == "turing_small"
        assert row.multi_choice is False
        assert row.pass_threshold == 0.0
        assert row.choices == []
        assert row.choice_scores == {}
        assert row.error_localizer_enabled is False


def test_pre_snapshot_rollback_end_to_end_walk(
    auth_client, organization, workspace, user
):
    from django.test import override_settings

    from evaluations.engine.instance import create_eval_instance

    # Subcase A: V3 multi -> V2 single, both with pre-snapshot NULL columns.
    base_cfg = {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "choices",
        "required_keys": ["input"],
        "rule_prompt": "Judge {{input}}",
        "model": "turing_large",
        "choices": ["A", "B"],
    }
    row_a = EvalTemplate.no_workspace_objects.create(
        name="rollback-walk-choices",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            **base_cfg,
            "multi_choice": False,
            "pass_threshold": 0.4,
            "choice_scores": {"A": 1.0, "B": 0.0},
        },
        criteria="Judge {{input}}",
        model="turing_large",
        choices=["A", "B"],
        choice_scores={"A": 1.0, "B": 0.0},
        multi_choice=False,
        pass_threshold=0.4,
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=row_a,
        config_snapshot={**base_cfg, "multi_choice": False, "pass_threshold": 0.5},
        criteria="V1 {{input}}",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        choices=None,
        choice_scores=None,
        multi_choice=None,
        pass_threshold=None,
    )
    v2 = EvalTemplateVersion.objects.create_version(
        eval_template=row_a,
        config_snapshot={
            **base_cfg,
            "multi_choice": False,
            "pass_threshold": 0.4,
            "choice_scores": {"A": 1.0, "B": 0.0},
        },
        criteria="V2 {{input}}",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        choices=None,
        choice_scores=None,
        multi_choice=None,
        pass_threshold=None,
    )
    v3 = EvalTemplateVersion.objects.create_version(
        eval_template=row_a,
        config_snapshot={
            **base_cfg,
            "multi_choice": True,
            "pass_threshold": 0.8,
            "choice_scores": {"A": 1.0, "B": 0.5},
        },
        criteria="V3 {{input}}",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        choices=None,
        choice_scores=None,
        multi_choice=None,
        pass_threshold=None,
    )

    resp_v3 = auth_client.put(_set_default_url(row_a.id, v3.id), {}, format="json")
    assert resp_v3.status_code == 200, resp_v3.data
    row_a.refresh_from_db()
    assert row_a.multi_choice is True
    assert row_a.pass_threshold == 0.8
    assert row_a.choice_scores == {"A": 1.0, "B": 0.5}

    # Pinned runtime build of V2 while row still holds V3 must honour V2's config_snapshot.
    with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=1):
        pinned_v2, _ = create_eval_instance(
            _CapturingEvaluator,
            row_a,
            model=None,
            version_number=v2.version_number,
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
        )
    assert pinned_v2.kwargs["multi_choice"] is False
    assert pinned_v2.kwargs["pass_threshold"] == 0.4
    assert pinned_v2.kwargs["choice_scores"] == {"A": 1.0, "B": 0.0}

    resp_v2 = auth_client.put(_set_default_url(row_a.id, v2.id), {}, format="json")
    assert resp_v2.status_code == 200, resp_v2.data

    # (i) DB row updated
    row_a.refresh_from_db()
    assert row_a.multi_choice is False
    assert row_a.pass_threshold == 0.4
    assert row_a.choice_scores == {"A": 1.0, "B": 0.0}
    assert row_a.choices == ["A", "B"]

    # (ii) GET /detail/
    detail_resp = auth_client.get(_detail_url(row_a.id))
    assert detail_resp.status_code == 200, detail_resp.data
    detail = detail_resp.data["result"]
    assert detail["multi_choice"] is False
    assert detail["pass_threshold"] == 0.4
    assert detail["choice_scores"] == {"A": 1.0, "B": 0.0}
    assert detail["has_unsaved_changes"] is False

    # (iii) GET /versions/
    versions_resp = auth_client.get(_versions_url(row_a.id))
    assert versions_resp.status_code == 200, versions_resp.data
    by_num = {v["version_number"]: v for v in versions_resp.data["result"]["versions"]}
    assert by_num[2]["multi_choice"] is False
    assert by_num[2]["pass_threshold"] == 0.4
    assert by_num[2]["choice_scores"] == {"A": 1.0, "B": 0.0}
    assert by_num[3]["multi_choice"] is True
    assert by_num[3]["pass_threshold"] == 0.8
    assert by_num[3]["choice_scores"] == {"A": 1.0, "B": 0.5}

    # (iv) Runtime create_eval_instance with EVAL_BUILD_FROM_VERSION_ENABLED=1
    with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=1):
        built_v2, _ = create_eval_instance(
            _CapturingEvaluator,
            row_a,
            model=None,
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
        )
    assert built_v2.kwargs["multi_choice"] is False
    assert built_v2.kwargs["pass_threshold"] == 0.4
    assert built_v2.kwargs["choice_scores"] == {"A": 1.0, "B": 0.0}

    # Subcase B: Choices V2 -> Pass/Fail V1 (choice_scores=None, no multi_choice)
    # and -> score V0 (popped choice_scores, no multi_choice).
    row_b = EvalTemplate.no_workspace_objects.create(
        name="rollback-walk-non-choice",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "model": "turing_large",
        },
        criteria="Check {{input}}",
        model="turing_large",
        visible_ui=True,
    )
    v_score = EvalTemplateVersion.objects.create_version(
        eval_template=row_b,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "model": "turing_large",
        },
        criteria="Score {{input}}",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        choices=None,
        choice_scores=None,
        multi_choice=None,
    )
    v_pf = EvalTemplateVersion.objects.create_version(
        eval_template=row_b,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "choice_scores": None,
            "model": "turing_large",
        },
        criteria="PassFail {{input}}",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        choices=None,
        choice_scores=None,
        multi_choice=None,
    )
    v_choices = EvalTemplateVersion.objects.create_version(
        eval_template=row_b,
        config_snapshot={
            "eval_type_id": "CustomPromptEvaluator",
            "output": "choices",
            "choices": ["X", "Y"],
            "multi_choice": True,
            "choice_scores": {"X": 1.0, "Y": 0.0},
            "model": "turing_large",
        },
        criteria="Choices {{input}}",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        choices=None,
        choice_scores=None,
        multi_choice=None,
    )

    for target_ver in (v_pf, v_score):
        assert (
            auth_client.put(
                _set_default_url(row_b.id, v_choices.id), {}, format="json"
            ).status_code
            == 200
        )
        row_b.refresh_from_db()
        assert row_b.multi_choice is True
        assert row_b.choice_scores == {"X": 1.0, "Y": 0.0}

        rb_resp = auth_client.put(
            _set_default_url(row_b.id, target_ver.id), {}, format="json"
        )
        assert rb_resp.status_code == 200, rb_resp.data
        row_b.refresh_from_db()
        assert row_b.multi_choice is False
        assert row_b.choice_scores is None

        d_resp = auth_client.get(_detail_url(row_b.id))
        assert d_resp.status_code == 200, d_resp.data
        assert d_resp.data["result"]["multi_choice"] is False
        assert d_resp.data["result"]["choice_scores"] is None
        assert d_resp.data["result"]["has_unsaved_changes"] is False

    v_list_b = auth_client.get(_versions_url(row_b.id))
    assert v_list_b.status_code == 200, v_list_b.data
    by_num_b = {v["version_number"]: v for v in v_list_b.data["result"]["versions"]}
    assert by_num_b[v_score.version_number]["multi_choice"] is False
    assert by_num_b[v_score.version_number]["choice_scores"] is None
    assert by_num_b[v_pf.version_number]["multi_choice"] is False
    assert by_num_b[v_pf.version_number]["choice_scores"] is None


def test_alignment_pass_recovers_config_values_and_preserves_pass_fail_and_null_parity(
    auth_client, organization, workspace, user
):
    from model_hub.services.eval_template_as_of import differing_graded_fields
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass
    from model_hub.views.separate_evals import _maybe_save_update_version

    # Part A: config-aware fill recovers v1's own config_snapshot (never row's newer values)
    # and leaves Pass/Fail v0's choice_scores=None un-overwritten.
    row_a_cfg = {
        "output": "choices",
        "eval_type_id": "CustomPromptEvaluator",
        "multi_choice": True,
        "pass_threshold": 0.8,
        "choices": ["X", "Y"],
        "choice_scores": {"X": 1.0, "Y": 0.0},
        "model": "turing_large",
    }
    row_a = EvalTemplate.no_workspace_objects.create(
        name="align-config-aware-a",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(row_a_cfg),
        criteria="Check {{response}}",
        model="turing_large",
        output_type_normalized="deterministic",
        multi_choice=True,
        pass_threshold=0.8,
        choices=["X", "Y"],
        choice_scores={"X": 1.0, "Y": 0.0},
        error_localizer_enabled=False,
        eval_tags=["llm"],
        visible_ui=True,
    )
    v0 = EvalTemplateVersion.objects.create_version(
        eval_template=row_a,
        config_snapshot={
            "output": "Pass/Fail",
            "eval_type_id": "CustomPromptEvaluator",
        },
        criteria="V0 {{response}}",
        model="",
        user=user,
        organization=organization,
        workspace=workspace,
        output_type_normalized="pass_fail",
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
        error_localizer_enabled=None,
        eval_tags=["llm"],
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=row_a,
        config_snapshot={
            "output": "choices",
            "eval_type_id": "CustomPromptEvaluator",
            "multi_choice": False,
            "pass_threshold": 0.4,
            "choices": ["Yes", "No"],
            "choice_scores": {"Yes": 1.0, "No": 0.0},
            "model": "gpt-4o",
        },
        criteria="V1 {{response}}",
        model="",
        user=user,
        organization=organization,
        workspace=workspace,
        output_type_normalized="deterministic",
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
        error_localizer_enabled=None,
        eval_tags=["llm"],
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=row_a,
        config_snapshot=dict(row_a_cfg),
        criteria=row_a.criteria,
        model=row_a.model,
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=True,
    )

    dry_a = run_alignment_pass(write=False, template_id=str(row_a.id))
    res_a = run_alignment_pass(write=True, template_id=str(row_a.id))
    assert dry_a["versions_filled"]["count"] == res_a["versions_filled"]["count"]
    assert dry_a["templates_aligned"]["count"] == res_a["templates_aligned"]["count"]
    assert res_a["templates_aligned"]["count"] == 0
    assert res_a["unalignable_templates"]["count"] == 0
    assert res_a["holes_after"]["row_has_value"]["total"] == 0

    v1.refresh_from_db()
    assert v1.multi_choice is False
    assert v1.pass_threshold == 0.4
    assert v1.choices == ["Yes", "No"]
    assert v1.choice_scores == {"Yes": 1.0, "No": 0.0}
    assert v1.model == "gpt-4o"

    v0.refresh_from_db()
    assert v0.multi_choice is False
    assert v0.choice_scores is None

    # Part B: Pass/Fail non-NULL row parity + 2-run idempotency + stuck choice_scores on score.
    pf_cfg = {
        "output": "Pass/Fail",
        "eval_type_id": "CustomPromptEvaluator",
        "choices": ["Passed", "Failed"],
    }
    pf_row = EvalTemplate.no_workspace_objects.create(
        name="align-pass-fail-parity",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(pf_cfg),
        criteria="Check {{response}}",
        model="turing_large",
        output_type_normalized="pass_fail",
        multi_choice=True,
        choices=["Passed", "Failed"],
        choice_scores=None,
        pass_threshold=0.5,
        error_localizer_enabled=False,
        eval_tags=["llm"],
        visible_ui=True,
    )
    pf_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=pf_row,
        config_snapshot=dict(pf_cfg),
        criteria=pf_row.criteria,
        model=pf_row.model,
        user=user,
        organization=organization,
        workspace=workspace,
        multi_choice=None,
        make_default=True,
    )
    assert differing_graded_fields(pf_row, pf_v1) == []

    pf_r1 = run_alignment_pass(write=True, template_id=str(pf_row.id))
    assert pf_r1["templates_aligned"]["count"] == 0
    assert pf_r1["holes_after"]["row_has_value"]["total"] == 0
    pf_v1.refresh_from_db()
    assert pf_v1.multi_choice is False
    assert differing_graded_fields(pf_row, pf_v1) == []

    pf_r2 = run_alignment_pass(write=True, template_id=str(pf_row.id))
    assert pf_r2["templates_aligned"]["count"] == 0
    assert pf_r2["versions_filled"]["count"] == 0

    # Genuine V2-multi -> V1-Pass/Fail rollback must still report multi_choice
    # both when V2 carries an explicit multi_choice key and when it omits it.
    for variant, v2_cfg in (
        (
            "with-key",
            {
                "output": "choices",
                "eval_type_id": "CustomPromptEvaluator",
                "multi_choice": True,
            },
        ),
        (
            "without-key",
            {
                "output": "choices",
                "eval_type_id": "CustomPromptEvaluator",
            },
        ),
    ):
        rb_row = EvalTemplate.no_workspace_objects.create(
            name=f"align-genuine-rollback-pf-{variant}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config=dict(v2_cfg),
            criteria="Check {{response}}",
            model="turing_large",
            multi_choice=True,
            visible_ui=True,
        )
        rb_v1 = EvalTemplateVersion.objects.create_version(
            eval_template=rb_row,
            config_snapshot={
                "output": "Pass/Fail",
                "eval_type_id": "CustomPromptEvaluator",
            },
            criteria=rb_row.criteria,
            model=rb_row.model,
            user=user,
            organization=organization,
            workspace=workspace,
            multi_choice=None,
        )
        assert "multi_choice" in differing_graded_fields(rb_row, rb_v1)

    # Stuck row.choice_scores on output="score" must STILL report ["choice_scores"].
    score_cfg = {"output": "score", "eval_type_id": "CustomPromptEvaluator"}
    score_row = EvalTemplate.no_workspace_objects.create(
        name="align-score-stuck-choice-scores",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(score_cfg),
        criteria="Score {{response}}",
        model="turing_large",
        choice_scores={"Yes": 1.0, "No": 0.0},
        multi_choice=False,
        visible_ui=True,
    )
    score_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=score_row,
        config_snapshot=dict(score_cfg),
        criteria=score_row.criteria,
        model=score_row.model,
        user=user,
        organization=organization,
        workspace=workspace,
        choice_scores=None,
        multi_choice=False,
        make_default=True,
    )
    assert differing_graded_fields(score_row, score_v1) == ["choice_scores"]

    # Part C: NULL-row self-snapshot & post-fill 2-run idempotency.
    full_cfg = {
        "output": "choices",
        "eval_type_id": "CustomPromptEvaluator",
        "model": "turing_large",
        "pass_threshold": 0.7,
        "choice_scores": {"Yes": 1.0, "No": 0.0},
        "choices": ["Yes", "No"],
        "multi_choice": True,
    }

    def _make_null_column_row(name):
        t = EvalTemplate.no_workspace_objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config=dict(full_cfg),
            criteria="Current {{response}}",
            model="turing_large",
            output_type_normalized="deterministic",
            error_localizer_enabled=False,
            eval_tags=["llm"],
            visible_ui=True,
        )
        EvalTemplate.all_objects.filter(pk=t.pk).update(
            model="",
            pass_threshold=None,
            choice_scores=None,
            choices=None,
            multi_choice=None,
        )
        t.refresh_from_db()
        return t

    # Subcase (i): older v1 differing on criteria -> Run 1 aligns & fills, Run 2 is 0/0.
    row_ci = _make_null_column_row("align-null-row-subcase-i")
    EvalTemplateVersion.objects.create_version(
        eval_template=row_ci,
        config_snapshot=dict(full_cfg),
        criteria="Old {{response}}",
        model="",
        user=user,
        organization=organization,
        workspace=workspace,
        output_type_normalized="deterministic",
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
        error_localizer_enabled=False,
        eval_tags=["llm"],
        make_default=True,
    )
    dry_ci = run_alignment_pass(write=False, template_id=str(row_ci.id))
    r1_ci = run_alignment_pass(write=True, template_id=str(row_ci.id))
    assert r1_ci["unalignable_templates"]["count"] == 0
    assert r1_ci["holes_after"]["row_has_value"]["total"] == 0
    assert r1_ci["templates_aligned"]["count"] == 1
    assert r1_ci["versions_filled"]["count"] == dry_ci["versions_filled"]["count"]

    new_v2 = EvalTemplateVersion.objects.get_default(row_ci)
    assert new_v2.model == "turing_large"
    assert new_v2.pass_threshold == 0.7
    assert new_v2.choice_scores == {"Yes": 1.0, "No": 0.0}
    assert new_v2.choices == ["Yes", "No"]
    assert new_v2.multi_choice is True

    r2_ci = run_alignment_pass(write=True, template_id=str(row_ci.id))
    assert r2_ci["templates_aligned"]["count"] == 0
    assert r2_ci["versions_filled"]["count"] == 0

    detail_ci = auth_client.get(_detail_url(row_ci.id))
    assert detail_ci.status_code == 200, detail_ci.data
    assert detail_ci.data["result"]["has_unsaved_changes"] is False
    assert (
        _maybe_save_update_version(row_ci, user=user, request_touches_graded_input=True)
        is None
    )

    # Subcase (ii): matching v1 with NULL/empty columns -> Run 1 fills, Run 2 is 0/0.
    row_cii = _make_null_column_row("align-null-row-subcase-ii")
    v1_cii = EvalTemplateVersion.objects.create_version(
        eval_template=row_cii,
        config_snapshot=dict(full_cfg),
        criteria=row_cii.criteria,
        model="",
        user=user,
        organization=organization,
        workspace=workspace,
        output_type_normalized="deterministic",
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
        error_localizer_enabled=False,
        eval_tags=["llm"],
        make_default=True,
    )
    assert differing_graded_fields(row_cii, v1_cii) == []
    r1_cii = run_alignment_pass(write=True, template_id=str(row_cii.id))
    assert r1_cii["unalignable_templates"]["count"] == 0
    assert r1_cii["holes_after"]["row_has_value"]["total"] == 0
    assert r1_cii["templates_aligned"]["count"] == 0
    assert r1_cii["versions_filled"]["count"] == 1
    v1_cii.refresh_from_db()
    assert v1_cii.model == "turing_large"
    assert v1_cii.pass_threshold == 0.7
    assert v1_cii.multi_choice is True

    r2_cii = run_alignment_pass(write=True, template_id=str(row_cii.id))
    assert r2_cii["templates_aligned"]["count"] == 0
    assert r2_cii["versions_filled"]["count"] == 0

    detail_cii = auth_client.get(_detail_url(row_cii.id))
    assert detail_cii.status_code == 200, detail_cii.data
    assert detail_cii.data["result"]["has_unsaved_changes"] is False
    assert (
        _maybe_save_update_version(
            row_cii, user=user, request_touches_graded_input=True
        )
        is None
    )

    # Genuine-drift pin: non-NULL version column against NULL row column with lacking
    # or disagreeing row.config key must still report ["pass_threshold"].
    row_missing_key = EvalTemplate.no_workspace_objects.create(
        name="align-null-row-genuine-drift-missing",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "choices"},
        criteria="Check {{response}}",
        model="turing_large",
    )
    EvalTemplate.all_objects.filter(pk=row_missing_key.pk).update(pass_threshold=None)
    row_missing_key.refresh_from_db()
    v_missing_key = EvalTemplateVersion.objects.create_version(
        eval_template=row_missing_key,
        config_snapshot={"output": "choices"},
        criteria=row_missing_key.criteria,
        model=row_missing_key.model,
        user=user,
        organization=organization,
        workspace=workspace,
        pass_threshold=0.7,
    )
    assert differing_graded_fields(row_missing_key, v_missing_key) == ["pass_threshold"]

    row_disagree = EvalTemplate.no_workspace_objects.create(
        name="align-null-row-genuine-drift-disagree",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "choices", "pass_threshold": 0.4},
        criteria="Check {{response}}",
        model="turing_large",
    )
    EvalTemplate.all_objects.filter(pk=row_disagree.pk).update(pass_threshold=None)
    row_disagree.refresh_from_db()
    v_disagree = EvalTemplateVersion.objects.create_version(
        eval_template=row_disagree,
        config_snapshot={"output": "choices", "pass_threshold": 0.4},
        criteria=row_disagree.criteria,
        model=row_disagree.model,
        user=user,
        organization=organization,
        workspace=workspace,
        pass_threshold=0.7,
    )
    assert differing_graded_fields(row_disagree, v_disagree) == ["pass_threshold"]


def test_restore_heals_legacy_null_columns_from_config_snapshot(
    auth_client, organization, workspace, user
):
    legacy_v1_cfg = {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "choices",
        "model": "small",
        "choices": ["Yes", "No"],
        "choice_scores": {"Yes": 1.0, "No": 0.0},
        "multi_choice": False,
        "pass_threshold": 0.4,
        "error_localizer_enabled": False,
    }
    drifted_v2_cfg = {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "choices",
        "model": "turing_large",
        "choices": ["X", "Y"],
        "choice_scores": {"X": 1.0, "Y": 0.5},
        "multi_choice": True,
        "pass_threshold": 0.85,
        "error_localizer_enabled": True,
    }
    row = EvalTemplate.no_workspace_objects.create(
        name="restore-heals-legacy-nulls",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(drifted_v2_cfg),
        criteria="V2 {{response}}",
        model="turing_large",
        choices=["X", "Y"],
        choice_scores={"X": 1.0, "Y": 0.5},
        multi_choice=True,
        pass_threshold=0.85,
        error_localizer_enabled=True,
        visible_ui=True,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot=dict(legacy_v1_cfg),
        criteria="V1 {{response}}",
        model="",
        user=user,
        organization=organization,
        workspace=workspace,
        choices=None,
        choice_scores=None,
        multi_choice=None,
        pass_threshold=None,
        error_localizer_enabled=None,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot=dict(drifted_v2_cfg),
        criteria="V2 {{response}}",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        choices=["X", "Y"],
        choice_scores={"X": 1.0, "Y": 0.5},
        multi_choice=True,
        pass_threshold=0.85,
        error_localizer_enabled=True,
        make_default=True,
    )

    resp = auth_client.post(_restore_url(row.id, v1.id), {}, format="json")
    assert resp.status_code == 200, resp.data
    v3 = EvalTemplateVersion.objects.get(id=resp.data["result"]["id"])
    assert v3.version_number == 3
    assert v3.is_default is True
    assert v3.model == "small"
    assert v3.choices == ["Yes", "No"]
    assert v3.choice_scores == {"Yes": 1.0, "No": 0.0}
    assert v3.multi_choice is False
    assert v3.pass_threshold == 0.4
    assert v3.error_localizer_enabled is False

    row.refresh_from_db()
    assert row.model == "small"
    assert row.choices == ["Yes", "No"]
    assert row.choice_scores == {"Yes": 1.0, "No": 0.0}
    assert row.multi_choice is False
    assert row.pass_threshold == 0.4
    assert row.error_localizer_enabled is False

    detail_resp = auth_client.get(_detail_url(row.id))
    assert detail_resp.status_code == 200, detail_resp.data
    assert detail_resp.data["result"]["has_unsaved_changes"] is False


def test_malformed_config_snapshot_values_never_raise_and_are_ignored(
    organization, workspace, user
):
    from types import SimpleNamespace

    from model_hub.services.eval_template_as_of import (
        apply_version_to_template,
        resolve_version_model,
        resolve_version_snapshot_field,
    )

    row = EvalTemplate.no_workspace_objects.create(
        name="malformed-cfg-snapshot",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "choices"},
        criteria="Check {{response}}",
        model="turing_large",
        choices=["Keep"],
        choice_scores={"Keep": 1.0},
        multi_choice=True,
        pass_threshold=0.6,
        error_localizer_enabled=True,
    )

    malformed_configs = [
        {
            "output": "choices",
            "multi_choice": "false",
            "pass_threshold": True,
            "choice_scores": {"": 2.0},
            "choices": [],
            "error_localizer_enabled": "yes",
            "model": "x" * 300,
        },
        {
            "output": "choices",
            "pass_threshold": 1.5,
            "choice_scores": {},
            "choices": {},
        },
        {
            "output": "choices",
            "pass_threshold": -0.1,
            "choice_scores": {"A": True},
        },
        {
            "output": ["Pass/Fail"],
            "multi_choice": "yes",
        },
        {
            "output": {"a": 1},
            "choice_scores": "not-a-dict",
        },
    ]

    for bad_cfg in malformed_configs:
        v = EvalTemplateVersion.objects.create_version(
            eval_template=row,
            config_snapshot=bad_cfg,
            criteria=row.criteria,
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            choices=None,
            choice_scores=None,
            multi_choice=None,
            pass_threshold=None,
            error_localizer_enabled=None,
        )
        assert resolve_version_model(v) == ""
        for fname in (
            "multi_choice",
            "pass_threshold",
            "choice_scores",
            "choices",
            "error_localizer_enabled",
        ):
            assert resolve_version_snapshot_field(v, fname) is None

        fields = apply_version_to_template(row, v)
        row.save(update_fields=fields)
        row.refresh_from_db()
        row.full_clean()
        assert row.model == "turing_large"
        assert row.choices == ["Keep"]
        assert row.choice_scores == {"Keep": 1.0}
        assert row.multi_choice is True
        assert row.pass_threshold == 0.6
        assert row.error_localizer_enabled is True

    # In-memory unit checks for non-JSON float edge cases (NaN, inf, huge int overflow).
    for bad_num_cfg in (
        {"output": "choices", "pass_threshold": float("nan")},
        {"output": "choices", "pass_threshold": float("inf")},
        {"output": "choices", "pass_threshold": 10**400},
        {"output": "choices", "choice_scores": {"A": float("nan")}},
        {"output": "choices", "choice_scores": {"A": float("inf")}},
        {"output": "choices", "choice_scores": {"A": 10**400}},
    ):
        stub = SimpleNamespace(
            config_snapshot=bad_num_cfg,
            pass_threshold=None,
            choice_scores=None,
        )
        assert resolve_version_snapshot_field(stub, "pass_threshold") is None
        assert resolve_version_snapshot_field(stub, "choice_scores") is None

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

    shared_config = {"output": "choices"}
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

    shared_config = {"output": "choices"}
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

    shared_config = {"output": "choices"}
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

    shared_config = {"output": "choices"}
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

    shared_config = {"output": "choices"}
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


def test_switch_on_recovers_config_snapshot_fallback_before_clearing_missing(
    organization, workspace, user
):
    from model_hub.services.eval_template_as_of import template_as_of_version

    cfg = {
        "output": "Pass/Fail",
        "eval_type_id": "CustomPromptEvaluator",
        "model": "gpt-4o",
        "pass_threshold": 0.7,
    }
    row = EvalTemplate.no_workspace_objects.create(
        name="switch-on-fallback-before-clear",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(cfg),
        criteria="Check {{response}}",
        model="turing_large",
        output_type_normalized="deterministic",
        pass_threshold=0.95,
        choice_scores={"Yes": 1.0},
        choices=["Yes", "No"],
        multi_choice=True,
        visible_ui=True,
    )
    version = EvalTemplateVersion.objects.create_version(
        eval_template=row,
        config_snapshot=dict(cfg),
        criteria="Check {{response}}",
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
        as_of = template_as_of_version(row, version)

    assert as_of.model == "gpt-4o"
    assert as_of.pass_threshold == 0.7
    assert as_of.multi_choice is False
    assert as_of.choice_scores is None
    assert as_of.output_type_normalized is None
    assert as_of.choices is None
