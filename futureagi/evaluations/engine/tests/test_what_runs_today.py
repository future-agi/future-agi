"""Pin what the evaluation engine builds an evaluator from in both switch states."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.test import override_settings

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from evaluations.engine.instance import create_eval_instance
from evaluations.engine.runner import EvalRequest, run_eval
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

pytestmark = pytest.mark.django_db

ROW_CONFIG = {
    "eval_type_id": "CustomPromptEvaluator",
    "output": "Pass/Fail",
    "required_keys": ["input"],
    "rule_prompt": "ROW instructions about {{input}}",
    "model": "gpt-4o-mini",
}


class _Stop(Exception):
    pass


@pytest.fixture(autouse=True)
def outside_lookups():
    with (
        patch(
            "evaluations.engine.instance._get_credentials_and_model",
            side_effect=lambda model, *_, **_kw: ("sk-test-not-real", "openai", model),
        ),
        patch(
            "evaluations.engine.params._get_few_shot_examples",
            return_value=[],
        ),
    ):
        yield


@pytest.fixture
def templates():
    org = Organization.objects.create(name="What runs today org")
    user = User.objects.create_user(
        email="what-runs-today@example.invalid",
        name="What runs today tester",
        organization=org,
    )
    ws = Workspace.objects.create(
        name="What runs today workspace",
        organization=org,
        created_by=user,
    )
    row_only = EvalTemplate.objects.create(
        name="Row only",
        organization=org,
        workspace=ws,
        config=dict(ROW_CONFIG),
    )
    with_version = EvalTemplate.objects.create(
        name="With version",
        organization=org,
        workspace=ws,
        config=dict(ROW_CONFIG),
    )
    EvalTemplateVersion.objects.create(
        eval_template=with_version,
        version_number=1,
        is_default=True,
        prompt_messages=[
            {
                "role": "system",
                "name": "eval_prompt",
                "content": "VERSION instructions about {{input}}",
            }
        ],
        model="gpt-4o",
        config_snapshot={
            **ROW_CONFIG,
            "rule_prompt": "VERSION instructions about {{input}}",
            "model": "gpt-4o",
        },
    )
    return SimpleNamespace(
        org=org,
        ws=ws,
        row_only=row_only,
        with_version=with_version,
    )


def build(template, org, ws, model=None):
    cls = Mock()
    _, criteria = create_eval_instance(
        cls,
        template,
        model=model,
        organization_id=str(org.id),
        workspace_id=str(ws.id),
    )
    return cls.call_args.kwargs, criteria


def build_through_run_eval(template, org, ws, model=None):
    cls = Mock()
    cls.return_value.run.side_effect = _Stop()
    with patch("evaluations.engine.runner.get_eval_class", return_value=cls):
        with pytest.raises(_Stop):
            run_eval(
                EvalRequest(
                    eval_template=template,
                    inputs={"input": "hello"},
                    model=model,
                    organization_id=str(org.id),
                    workspace_id=str(ws.id),
                )
            )
    return cls.call_args.kwargs, cls.return_value.run.call_args.kwargs


@pytest.mark.parametrize("enabled", [0, 1])
def test_create_eval_instance_builds_from_row_when_off_and_default_version_when_on(
    templates, enabled
):
    with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=enabled):
        with_kwargs, with_criteria = build(
            templates.with_version, templates.org, templates.ws
        )
        row_kwargs, row_criteria = build(
            templates.row_only, templates.org, templates.ws
        )
    assert with_criteria is None
    assert row_criteria is None
    if enabled:
        assert with_kwargs["rule_prompt"] == "VERSION instructions about {{input}}"
        assert with_kwargs["model"] == "gpt-4o"
        assert with_kwargs != row_kwargs
    else:
        assert with_kwargs["rule_prompt"] == "ROW instructions about {{input}}"
        assert with_kwargs["model"] == "gpt-4o-mini"
        assert with_kwargs == row_kwargs


@pytest.mark.parametrize("enabled", [0, 1])
def test_run_eval_builds_from_row_when_off_and_default_version_when_on(
    templates, enabled
):
    with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=enabled):
        with_kwargs, with_run_kwargs = build_through_run_eval(
            templates.with_version, templates.org, templates.ws
        )
        row_kwargs, row_run_kwargs = build_through_run_eval(
            templates.row_only, templates.org, templates.ws
        )
    if enabled:
        assert with_kwargs["rule_prompt"] == "VERSION instructions about {{input}}"
        assert with_kwargs["model"] == "gpt-4o"
        assert with_kwargs != row_kwargs
    else:
        assert with_kwargs["rule_prompt"] == "ROW instructions about {{input}}"
        assert with_kwargs["model"] == "gpt-4o-mini"
        assert with_kwargs == row_kwargs
        assert with_run_kwargs == row_run_kwargs


@pytest.mark.parametrize("enabled", [0, 1])
def test_today_a_bindings_model_is_the_model_built_with(templates, enabled):
    with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=enabled):
        kwargs, _ = build(
            templates.with_version,
            templates.org,
            templates.ws,
            model="gpt-4.1-mini",
        )
    assert kwargs["model"] == "gpt-4.1-mini"
