"""Tests for resolving the optimiser's evaluation template from saved versions."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from django.db import OperationalError, transaction
from django.db.models import QuerySet
from django.test import override_settings

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from evaluations.engine import instance as eval_instance_module
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.services import eval_template_as_of as eval_template_as_of_module
from model_hub.services.eval_template_as_of import (
    TemplateCopyNotSaveable,
    is_template_version_copy,
)
from model_hub.services.optimiser_eval_template import (
    OptimiserEvalTemplate,
    model_for_optimiser_eval,
    stored_binding_model,
    template_for_optimiser_eval,
)
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import workspace_context

SETTING_NAME = "EVAL_BUILD_FROM_VERSION_ENABLED"


def _make_org_ws_user(prefix: str = "opt-tpl", *, is_default_ws: bool = True):
    tag = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"{prefix}-org-{tag}")
    user = User.objects.create_user(
        email=f"{prefix}-{tag}@example.invalid",
        password="testpassword123",
        name=f"{prefix} tester",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    workspace = Workspace.objects.create(
        name=f"{prefix}-ws-{tag}",
        organization=org,
        is_default=is_default_ws,
        is_active=True,
        created_by=user,
    )
    return org, workspace, user


def _make_diverged_template(*, is_default_ws: bool = True):
    org, workspace, user = _make_org_ws_user(
        "opt-diverged", is_default_ws=is_default_ws
    )
    row_config = {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "choices",
        "required_keys": ["input"],
        "rule_prompt": "ROW prompt {{input}}",
        "model": "row-model-a",
        "check_internet": True,
    }
    template = EvalTemplate.no_workspace_objects.create(
        name=f"opt-diverged-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(row_config),
        criteria="ROW prompt {{input}}",
        model="row-model-a",
        pass_threshold=0.9,
        choices=["RowYes", "RowNo"],
        choice_scores={"RowYes": 1.0, "RowNo": 0.0},
        multi_choice=True,
        visible_ui=True,
    )
    version_config = {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "choices",
        "required_keys": ["input"],
        "rule_prompt": "VERSION prompt {{input}}",
        "model": "version-model-b",
        "check_internet": False,
    }
    version = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        prompt_messages=[
            {
                "role": "system",
                "name": "eval_prompt",
                "content": "VERSION prompt {{input}}",
            }
        ],
        config_snapshot=dict(version_config),
        criteria="VERSION prompt {{input}}",
        model="version-model-b",
        pass_threshold=0.35,
        choices=["Yes", "No"],
        choice_scores={"Yes": 0.8, "No": 0.2},
        multi_choice=False,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    return org, workspace, user, template, version


@pytest.mark.django_db
class TestTemplateForOptimiserEval:
    def test_switch_on_returns_version_copy_with_default_version_model_and_single_calls(
        self, monkeypatch
    ):
        _org, _ws, _user, template, version = _make_diverged_template()

        resolve_calls = []
        real_resolve = eval_instance_module.resolve_version

        def spy_resolve(*args, **kwargs):
            resolve_calls.append((args, kwargs))
            return real_resolve(*args, **kwargs)

        copy_calls = []
        real_as_of = eval_template_as_of_module.template_as_of_version

        def spy_as_of(*args, **kwargs):
            copy_calls.append((args, kwargs))
            return real_as_of(*args, **kwargs)

        monkeypatch.setattr(eval_instance_module, "resolve_version", spy_resolve)
        monkeypatch.setattr(
            eval_template_as_of_module, "template_as_of_version", spy_as_of
        )

        with override_settings(**{SETTING_NAME: 1}):
            result = template_for_optimiser_eval(template)

        assert isinstance(result, OptimiserEvalTemplate)
        assert result.built_from_row is True
        assert result.version == version
        assert is_template_version_copy(result.template) is True
        assert result.template is not template
        assert result.template.model == "version-model-b"
        assert result.template.criteria == "VERSION prompt {{input}}"
        assert result.template.config["rule_prompt"] == "VERSION prompt {{input}}"
        assert result.template.pass_threshold == 0.35
        assert template.model == "row-model-a"
        assert len(resolve_calls) == 1
        assert len(copy_calls) == 1

    @pytest.mark.parametrize("as_str", [False, True])
    def test_switch_on_held_object_with_only_id_returns_version_copy(self, as_str):
        _org, _ws, _user, template, version = _make_diverged_template()
        held = SimpleNamespace(id=str(template.id) if as_str else template.id)

        with override_settings(**{SETTING_NAME: 1}):
            result = template_for_optimiser_eval(held)

        assert result.built_from_row is True
        assert result.version == version
        assert is_template_version_copy(result.template) is True
        assert result.template.model == "version-model-b"
        assert result.template.criteria == "VERSION prompt {{input}}"

    def test_switch_on_unsaved_template_with_stale_config_uses_rows_version(self):
        _org, _ws, _user, template, version = _make_diverged_template()
        held = EvalTemplate(
            id=template.id,
            name="stale-name",
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "rule_prompt": "STALE held prompt",
                "model": "stale-held-model",
            },
            criteria="STALE held criteria",
            model="stale-held-model",
        )
        assert held._state.adding is True

        with override_settings(**{SETTING_NAME: 1}):
            result = template_for_optimiser_eval(held)

        assert result.built_from_row is True
        assert result.version == version
        assert is_template_version_copy(result.template) is True
        assert result.template.model == "version-model-b"
        assert result.template.config["rule_prompt"] == "VERSION prompt {{input}}"
        assert result.template.criteria == "VERSION prompt {{input}}"
        assert result.template.name == template.name

    def test_switch_on_template_with_no_versions_returns_copy_of_row(self):
        org, workspace, _user = _make_org_ws_user("opt-no-ver")
        template = EvalTemplate.no_workspace_objects.create(
            name=f"opt-no-ver-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "output": "Pass/Fail",
                "rule_prompt": "Unversioned row prompt",
                "model": "row-only-model",
            },
            criteria="Unversioned row prompt",
            model="row-only-model",
            pass_threshold=0.6,
        )
        held = SimpleNamespace(id=template.id)

        with override_settings(**{SETTING_NAME: 1}):
            result = template_for_optimiser_eval(held)

        assert result.built_from_row is True
        assert result.version is None
        assert is_template_version_copy(result.template) is True
        assert result.template is not template
        assert result.template.model == "row-only-model"
        assert result.template.criteria == "Unversioned row prompt"
        assert result.template.config["rule_prompt"] == "Unversioned row prompt"
        with pytest.raises(TemplateCopyNotSaveable):
            result.template.save()

    @pytest.mark.parametrize(
        "exc",
        [
            RuntimeError("resolve failure"),
            ValueError("resolve value failure"),
            OperationalError("db offline"),
        ],
    )
    def test_switch_on_resolve_version_error_propagates_loudly(self, monkeypatch, exc):
        _org, _ws, _user, template, _version = _make_diverged_template()

        def failing_resolve(*_args, **_kwargs):
            raise exc

        monkeypatch.setattr(eval_instance_module, "resolve_version", failing_resolve)

        with (
            override_settings(**{SETTING_NAME: 1}),
            pytest.raises(type(exc), match=str(exc)) as exc_info,
        ):
            template_for_optimiser_eval(template)
        assert exc_info.value is exc

    def test_switch_on_row_lookup_database_error_propagates_loudly(self, monkeypatch):
        _org, _ws, _user, template, _version = _make_diverged_template()
        db_error = OperationalError("row lookup db failure")

        real_get = QuerySet.get

        def failing_get(queryset, *args, **kwargs):
            # Only the template row read fails, however its query is built.
            if queryset.model is EvalTemplate:
                raise db_error
            return real_get(queryset, *args, **kwargs)

        monkeypatch.setattr(QuerySet, "get", failing_get)

        with (
            override_settings(**{SETTING_NAME: 1}),
            pytest.raises(OperationalError, match="row lookup db failure") as exc_info,
        ):
            template_for_optimiser_eval(template)
        assert exc_info.value is db_error

    def test_switch_on_finds_row_when_other_workspace_is_in_context(self):
        org, _ws_a, user, template, version = _make_diverged_template(
            is_default_ws=False
        )
        ws_b = Workspace.objects.create(
            name=f"opt-other-ws-{uuid.uuid4().hex[:8]}",
            organization=org,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        held = SimpleNamespace(id=template.id)

        with (
            override_settings(**{SETTING_NAME: 1}),
            workspace_context(ws_b, organization=org),
        ):
            with pytest.raises(EvalTemplate.DoesNotExist):
                EvalTemplate.objects.get(id=template.id)

            result = template_for_optimiser_eval(held)

        assert result.built_from_row is True
        assert result.version == version
        assert is_template_version_copy(result.template) is True
        assert result.template.model == "version-model-b"

    def test_pin_switch_off_returns_held_object_with_zero_queries(
        self, django_assert_num_queries
    ):
        _org, _ws, _user, template, _version = _make_diverged_template()
        stub = SimpleNamespace(id=template.id, model="stub-model")

        with override_settings(**{SETTING_NAME: 0}):
            with django_assert_num_queries(0):
                row_result = template_for_optimiser_eval(template)
                stub_result = template_for_optimiser_eval(stub)

        assert row_result.template is template
        assert row_result.version is None
        assert row_result.built_from_row is False

        assert stub_result.template is stub
        assert stub_result.version is None
        assert stub_result.built_from_row is False

    @pytest.mark.parametrize(
        "held",
        [
            None,
            SimpleNamespace(name="no-id-attr"),
            SimpleNamespace(id=None),
            SimpleNamespace(id=""),
            SimpleNamespace(id="not-a-valid-uuid"),
            SimpleNamespace(id=12345),
            SimpleNamespace(id=True),
            SimpleNamespace(id=uuid.uuid4()),
        ],
    )
    def test_pin_switch_on_missing_malformed_or_unknown_row_returns_held_object(
        self, held
    ):
        with override_settings(**{SETTING_NAME: 1}):
            result = template_for_optimiser_eval(held)

        assert result.template is held
        assert result.version is None
        assert result.built_from_row is False

    def test_switch_on_reads_the_row_and_its_version_in_two_queries(
        self, django_assert_num_queries
    ):
        # The row and its organization in one query, the version in the other.
        _org, _ws, _user, template, version = _make_diverged_template()
        held = SimpleNamespace(id=template.id)

        with override_settings(**{SETTING_NAME: 1}):
            with django_assert_num_queries(2):
                result = template_for_optimiser_eval(held)

        assert result.version == version

    def test_pin_switch_on_soft_deleted_row_returns_held_object(self):
        _org, _ws, _user, template, _version = _make_diverged_template()
        EvalTemplate.all_objects.filter(pk=template.pk).update(deleted=True)
        held = SimpleNamespace(id=template.id, model="held-fallback")

        with override_settings(**{SETTING_NAME: 1}):
            result = template_for_optimiser_eval(held)

        assert result.template is held
        assert result.version is None
        assert result.built_from_row is False

    def test_pin_returned_copy_refuses_save_and_delete_and_works_in_atomic_block(self):
        _org, _ws, _user, template, version = _make_diverged_template()

        with override_settings(**{SETTING_NAME: 1}), transaction.atomic():
            result = template_for_optimiser_eval(template)
            assert result.version == version
            assert EvalTemplate.no_workspace_objects.filter(pk=template.pk).exists()

        with pytest.raises(TemplateCopyNotSaveable):
            result.template.save()
        with pytest.raises(TemplateCopyNotSaveable):
            result.template.delete()


class TestModelForOptimiserEval:
    @pytest.mark.parametrize(
        "binding_model, template, fallback_model, expected",
        [
            ("binding-m", SimpleNamespace(model="tpl-m"), "fallback-m", "binding-m"),
            (None, SimpleNamespace(model="tpl-m"), "fallback-m", "tpl-m"),
            ("", SimpleNamespace(model="tpl-m"), "fallback-m", "tpl-m"),
            (None, SimpleNamespace(model=None), "fallback-m", "fallback-m"),
            ("", SimpleNamespace(model=""), "fallback-m", "fallback-m"),
            (None, SimpleNamespace(model=""), "fallback-m", "fallback-m"),
            ("", SimpleNamespace(model=None), "fallback-m", "fallback-m"),
            (None, SimpleNamespace(model=None), None, None),
            ("", SimpleNamespace(model=""), "", None),
            ("", SimpleNamespace(model=None), "", None),
            (None, None, "fallback-m", "fallback-m"),
            (None, None, None, None),
            ("", SimpleNamespace(), "fallback-m", "fallback-m"),
        ],
    )
    def test_model_precedence_and_empty_handling(
        self, binding_model, template, fallback_model, expected
    ):
        assert (
            model_for_optimiser_eval(
                binding_model=binding_model,
                template=template,
                fallback_model=fallback_model,
            )
            == expected
        )

    @pytest.mark.django_db
    @pytest.mark.parametrize("row_model", ["row-model-a", None])
    def test_version_copy_with_empty_version_model_picks_config_snapshot_model(
        self, row_model
    ):
        org, workspace, user = _make_org_ws_user("opt-empty-vm")
        template = EvalTemplate.no_workspace_objects.create(
            name=f"opt-empty-vm-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "output": "Pass/Fail",
                "required_keys": ["input"],
                "rule_prompt": "ROW {{input}}",
                "model": "row-model-a",
            },
            criteria="ROW {{input}}",
            model=row_model,
            pass_threshold=0.5,
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={
                "eval_type_id": "CustomPromptEvaluator",
                "output": "Pass/Fail",
                "required_keys": ["input"],
                "rule_prompt": "V1 {{input}}",
                "model": "gpt-4o",
            },
            criteria="V1 {{input}}",
            model="",
            user=user,
            organization=org,
            workspace=workspace,
            make_default=True,
        )

        with override_settings(**{SETTING_NAME: 1}):
            result = template_for_optimiser_eval(template)

        assert is_template_version_copy(result.template) is True
        assert result.template.config["model"] == "gpt-4o"
        assert (
            model_for_optimiser_eval(
                binding_model=None,
                template=result.template,
                fallback_model="turing_large",
            )
            == "gpt-4o"
        )
        assert (
            model_for_optimiser_eval(
                binding_model="explicit-binding-m",
                template=result.template,
                fallback_model="turing_large",
            )
            == "explicit-binding-m"
        )

    def test_non_copy_template_keeps_template_model_over_config_model(self):
        non_copy = SimpleNamespace(
            model="row-model-a",
            config={"model": "config-only-model"},
        )
        assert is_template_version_copy(non_copy) is False
        assert (
            model_for_optimiser_eval(
                binding_model=None,
                template=non_copy,
                fallback_model="turing_large",
            )
            == "row-model-a"
        )

    @pytest.mark.django_db
    def test_version_copy_without_config_model_falls_back_to_template_model(self):
        org, workspace, user = _make_org_ws_user("opt-no-cfg-m")
        template = EvalTemplate.no_workspace_objects.create(
            name=f"opt-no-cfg-m-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "output": "Pass/Fail",
                "required_keys": ["input"],
                "rule_prompt": "ROW {{input}}",
            },
            criteria="ROW {{input}}",
            model="row-model-a",
            pass_threshold=0.5,
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={
                "eval_type_id": "CustomPromptEvaluator",
                "output": "Pass/Fail",
                "required_keys": ["input"],
                "rule_prompt": "V1 {{input}}",
            },
            criteria="V1 {{input}}",
            model="version-only-m",
            user=user,
            organization=org,
            workspace=workspace,
            make_default=True,
        )

        with override_settings(**{SETTING_NAME: 1}):
            result = template_for_optimiser_eval(template)

        assert is_template_version_copy(result.template) is True
        assert (
            model_for_optimiser_eval(
                binding_model=None,
                template=result.template,
                fallback_model="turing_large",
            )
            == "version-only-m"
        )


class TestStoredBindingModel:
    @pytest.mark.parametrize(
        "enabled, eval_data, expected",
        [
            # Switch ON: binding_model wins whenever key is present (even empty).
            (1, {"binding_model": "binding-m", "model": "row-m"}, "binding-m"),
            (1, {"binding_model": None, "model": "row-m"}, None),
            (1, {"binding_model": "", "model": "row-m"}, ""),
            # Switch ON: missing key falls back to legacy "model".
            (1, {"model": "row-m"}, "row-m"),
            (1, {}, None),
            # Switch OFF: always reads "model", ignoring "binding_model".
            (0, {"binding_model": "binding-m", "model": "row-m"}, "row-m"),
            (0, {"binding_model": None, "model": "row-m"}, "row-m"),
            (0, {"binding_model": "", "model": "row-m"}, "row-m"),
            (0, {"model": "row-m"}, "row-m"),
            (0, {}, None),
        ],
    )
    def test_stored_binding_model_on_and_off(self, enabled, eval_data, expected):
        with override_settings(**{SETTING_NAME: enabled}):
            assert stored_binding_model(eval_data) == expected

    def test_stored_binding_model_pairs_with_model_for_optimiser_eval(self):
        eval_data = {"binding_model": None, "model": "row-model-a"}
        version_copy = SimpleNamespace(model="version-model-b")

        with override_settings(**{SETTING_NAME: 1}):
            assert (
                model_for_optimiser_eval(
                    binding_model=stored_binding_model(eval_data),
                    template=version_copy,
                    fallback_model="fallback-m",
                )
                == "version-model-b"
            )

        with override_settings(**{SETTING_NAME: 0}):
            assert (
                model_for_optimiser_eval(
                    binding_model=stored_binding_model(eval_data),
                    template=version_copy,
                    fallback_model="fallback-m",
                )
                == "row-model-a"
            )
