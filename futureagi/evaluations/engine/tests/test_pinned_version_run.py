"""A version the caller resolved (a binding's live pin) is what the engine
builds an evaluator from; without one, nothing changes."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from evaluations.engine.instance import (
    create_eval_instance,
    prepare_jev_config,
    with_version_config,
)
from evaluations.engine.runner import EvalRequest, run_eval
from model_hub.models.choices import OwnerChoices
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
            "evaluations.engine.instance._get_credentials",
            return_value=("sk-test-not-real", "openai"),
        ),
        patch(
            "evaluations.engine.params._get_few_shot_examples",
            return_value=[],
        ),
    ):
        yield


@pytest.fixture
def setup():
    org = Organization.objects.create(name="Pinned version org")
    user = User.objects.create_user(
        email="pinned-version@example.invalid",
        name="Pinned version tester",
        organization=org,
    )
    ws = Workspace.objects.create(
        name="Pinned version workspace",
        organization=org,
        created_by=user,
    )
    template = EvalTemplate.objects.create(
        name="Pinned",
        organization=org,
        workspace=ws,
        config=dict(ROW_CONFIG),
        pass_threshold=0.5,
    )
    pinned = EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        prompt_messages=[
            {
                "role": "system",
                "name": "eval_prompt",
                "content": "PINNED instructions about {{input}}",
            }
        ],
        criteria="PINNED criteria",
        model="gpt-4o",
        pass_threshold=0.8,
        # The snapshot's prompt and model differ from the version's own, so a
        # test can tell which one ran.
        config_snapshot={
            **ROW_CONFIG,
            "rule_prompt": "SNAPSHOT instructions about {{input}}",
            "model": "gpt-4.1",
            "check_internet": True,
        },
    )
    return SimpleNamespace(org=org, ws=ws, template=template, pinned=pinned)


def build(setup, *, model=None, resolved_version=None, runtime_config=None):
    cls = Mock()
    _, criteria = create_eval_instance(
        cls,
        setup.template,
        model=model,
        runtime_config=runtime_config,
        organization_id=str(setup.org.id),
        workspace_id=str(setup.ws.id),
        resolved_version=resolved_version,
    )
    return cls.call_args.kwargs, criteria


def test_a_pinned_version_builds_from_its_prompt_model_and_snapshot(setup):
    kwargs, criteria = build(setup, resolved_version=setup.pinned)
    assert kwargs["rule_prompt"] == "PINNED instructions about {{input}}"
    assert kwargs["model"] == "gpt-4o"
    assert kwargs["check_internet"] is True
    assert kwargs["pass_threshold"] == 0.8
    assert criteria == "PINNED instructions about {{input}}"


def test_the_pinned_model_beats_the_configs_model(setup):
    with patch(
        "evaluations.engine.instance._get_credentials",
        return_value=("sk-test-not-real", "openai"),
    ) as credentials:
        kwargs, _ = build(setup, model="gpt-4.1-mini", resolved_version=setup.pinned)
    assert kwargs["model"] == "gpt-4o"
    assert kwargs["rule_prompt"] == "PINNED instructions about {{input}}"
    # The key is looked up for the model that runs.
    assert credentials.call_args.args[0] == "gpt-4o"


@pytest.mark.parametrize("owner", [OwnerChoices.USER.value, OwnerChoices.SYSTEM.value])
def test_a_pinned_futureagi_eval_runs_the_versions_model_and_criteria(setup, owner):
    from sdk.utils.helpers import _get_api_call_type
    from tfc.constants.api_calls import APICallTypeChoices

    template = EvalTemplate.objects.create(
        # A user-owned template's name must pass validate_eval_name.
        name="pinned-rules",
        organization=setup.org,
        workspace=setup.ws,
        owner=owner,
        model="turing_small",
        criteria="ROW criteria",
        config={"eval_type_id": "DeterministicEvaluator", "required_keys": ["input"]},
    )
    version = EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        criteria="PINNED criteria",
        model="turing_flash",
    )
    cls = Mock()
    create_eval_instance(
        cls,
        template,
        # The binding's model, which the pin displaces.
        model="turing_large",
        organization_id=str(setup.org.id),
        workspace_id=str(setup.ws.id),
        is_futureagi=True,
        resolved_version=version,
    )
    kwargs = cls.call_args.kwargs
    assert kwargs["model_type"] == "turing_flash"
    assert kwargs["rule_prompt"] == "PINNED criteria"
    # The run is metered as the model it is built with.
    assert (
        _get_api_call_type(
            version.model or "turing_large",
            template=with_version_config(template, version),
        )
        == APICallTypeChoices.TURING_FLASH_EVALUATOR.value
    )
    template.refresh_from_db()
    assert (template.model, template.criteria) == ("turing_small", "ROW criteria")


def test_a_setting_missing_from_the_pinned_snapshot_stays_off(setup):
    EvalTemplate.no_workspace_objects.filter(id=setup.template.id).update(
        config={
            **ROW_CONFIG,
            "check_internet": True,
            "tools": {"web_search": True},
        }
    )
    setup.template.refresh_from_db()
    # Saved before either setting existed on the template.
    version = EvalTemplateVersion.objects.create(
        eval_template=setup.template,
        version_number=2,
        model="gpt-4o",
        config_snapshot=dict(ROW_CONFIG),
    )
    kwargs, _ = build(setup, resolved_version=version)
    assert kwargs["check_internet"] is False
    pinned = with_version_config(setup.template, version)
    assert "tools" not in pinned.config
    assert pinned.config == ROW_CONFIG


def _choices_run(setup, version):
    """Run the engine with an evaluator that always answers ``Yes``."""
    raw = SimpleNamespace(
        eval_results=[{"data": "Yes", "failure": None, "reason": "picked Yes"}]
    )
    cls = Mock(return_value=SimpleNamespace(run=lambda **_: raw))
    with patch("evaluations.engine.runner.get_eval_class", return_value=cls):
        return run_eval(
            EvalRequest(
                eval_template=setup.template,
                inputs={"input": "hello"},
                organization_id=str(setup.org.id),
                workspace_id=str(setup.ws.id),
                pinned_version=version,
            )
        )


CHOICES_CONFIG = {**ROW_CONFIG, "output": "choices"}


def test_a_pinned_choices_eval_scores_with_the_versions_scores(setup):
    EvalTemplate.no_workspace_objects.filter(id=setup.template.id).update(
        config=dict(CHOICES_CONFIG),
        choices=["Yes", "No"],
        choice_scores={"Yes": 0.0, "No": 1.0},
    )
    setup.template.refresh_from_db()
    version = EvalTemplateVersion.objects.create(
        eval_template=setup.template,
        version_number=2,
        model="gpt-4o",
        config_snapshot=dict(CHOICES_CONFIG),
        choices=["Yes", "No"],
        choice_scores={"Yes": 1.0, "No": 0.0},
    )
    result = _choices_run(setup, version)
    assert result.value == {"score": 1.0, "choice": "Yes"}


def test_a_pinned_version_without_scores_keeps_the_rows(setup):
    EvalTemplate.no_workspace_objects.filter(id=setup.template.id).update(
        config=dict(CHOICES_CONFIG),
        choices=["Yes", "No"],
        choice_scores={"Yes": 0.0, "No": 1.0},
    )
    setup.template.refresh_from_db()
    # Saved before scores were recorded on versions.
    version = EvalTemplateVersion.objects.create(
        eval_template=setup.template,
        version_number=2,
        model="gpt-4o",
        config_snapshot=dict(CHOICES_CONFIG),
    )
    result = _choices_run(setup, version)
    assert result.value == {"score": 0.0, "choice": "Yes"}


@pytest.mark.requires_ee
def test_a_pinned_version_without_choice_scores_keeps_the_templates():
    pytest.importorskip("ee.jev.mapping")
    template = SimpleNamespace(
        config={"eval_type_id": "CustomPromptEvaluator", "output": "choices"},
        choice_scores={"Yes": 1.0, "No": 0.0},
        choices=["Yes", "No"],
        multi_choice=False,
        pass_threshold=0.5,
    )
    version = SimpleNamespace(
        config_snapshot={},
        prompt_messages=[],
        model="",
        choice_scores=None,
        pass_threshold=None,
    )
    with patch("ee.jev.mapping.validate_jev_mapping") as validate:
        validate.return_value.to_dict.return_value = {}
        effective = prepare_jev_config(template, {}, "jev-1.14.0", version, None)
    assert effective["choice_scores"] == {"Yes": 1.0, "No": 0.0}
    assert validate.call_args.kwargs["choice_scores"] == {"Yes": 1.0, "No": 0.0}


def test_without_a_pin_the_row_builds_as_before(setup):
    kwargs, criteria = build(setup)
    assert kwargs["rule_prompt"] == "ROW instructions about {{input}}"
    assert kwargs["model"] == "gpt-4o-mini"
    assert kwargs["check_internet"] is False
    assert kwargs["pass_threshold"] == 0.5
    assert criteria is None


def test_the_stored_template_is_not_changed(setup):
    before = dict(setup.template.config)
    pinned = with_version_config(setup.template, setup.pinned)
    assert pinned is not setup.template
    assert pinned.config["check_internet"] is True
    assert pinned.criteria == "PINNED criteria"
    assert setup.template.config == before
    setup.template.refresh_from_db()
    assert setup.template.config == before


def test_a_version_with_no_snapshot_or_criteria_leaves_the_template(setup):
    bare = SimpleNamespace(config_snapshot={}, criteria="")
    assert with_version_config(setup.template, bare) is setup.template


def test_run_eval_hands_the_pin_to_instance_creation(setup):
    cls = Mock()
    cls.return_value.run.side_effect = _Stop()
    with patch("evaluations.engine.runner.get_eval_class", return_value=cls):
        with pytest.raises(_Stop):
            run_eval(
                EvalRequest(
                    eval_template=setup.template,
                    inputs={"input": "hello"},
                    organization_id=str(setup.org.id),
                    workspace_id=str(setup.ws.id),
                    pinned_version=setup.pinned,
                )
            )
    kwargs = cls.call_args.kwargs
    assert kwargs["rule_prompt"] == "PINNED instructions about {{input}}"
    assert kwargs["model"] == "gpt-4o"
