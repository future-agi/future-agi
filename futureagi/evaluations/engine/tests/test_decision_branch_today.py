"""Pin what the decision branch builds an evaluator from today."""

from unittest.mock import Mock, patch

import pytest

pytest.importorskip("ee.evals.llm.jev_evaluator.evaluator")

from accounts.models.organization import Organization  # noqa: E402
from accounts.models.user import User  # noqa: E402
from accounts.models.workspace import Workspace  # noqa: E402
from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator  # noqa: E402
from evaluations.engine.instance import create_eval_instance  # noqa: E402
from model_hub.models.evals_metric import (  # noqa: E402
    EvalTemplate,
    EvalTemplateVersion,
)
from tfc.constants.roles import OrganizationRoles  # noqa: E402

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]

JEV_ROW_CONFIG = {
    "eval_type_id": "CustomPromptEvaluator",
    "output": "Pass/Fail",
    "required_keys": ["input"],
    "rule_prompt": "ROW instructions about {{input}}",
    "model": "jev-latest",
}


@pytest.fixture(autouse=True)
def outside_lookups():
    with (
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            return_value="org-typesafe-key-test",
        ),
        patch("tfc.capabilities.service.check_or_raise"),
        patch(
            "evaluations.engine.instance._get_credentials",
            side_effect=AssertionError(
                "the decision branch must not look up a chat key"
            ),
        ),
    ):
        yield


def test_today_the_decision_branch_builds_from_the_row_not_a_differing_default_version():
    org = Organization.objects.create(name="Decision branch today org")
    user = User.objects.create_user(
        email="decision-branch-today@example.invalid",
        name="Decision branch today tester",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    ws = Workspace.objects.create(
        name="Decision branch today workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    jev_row_only = EvalTemplate.objects.create(
        name="Decision row only",
        organization=org,
        workspace=ws,
        config=dict(JEV_ROW_CONFIG),
        pass_threshold=0.5,
    )
    jev_with_version = EvalTemplate.objects.create(
        name="Decision with version",
        organization=org,
        workspace=ws,
        config=dict(JEV_ROW_CONFIG),
        pass_threshold=0.5,
    )
    EvalTemplateVersion.objects.create(
        eval_template=jev_with_version,
        version_number=1,
        is_default=True,
        model="jev-1.13.0",
        pass_threshold=0.7,
        config_snapshot={
            **JEV_ROW_CONFIG,
            "rule_prompt": "VERSION instructions about {{input}}",
            "model": "jev-1.13.0",
        },
        organization=org,
        workspace=ws,
    )

    def build(template):
        instance, criteria = create_eval_instance(
            Mock(),
            template,
            organization_id=str(org.id),
            workspace_id=str(ws.id),
        )
        assert criteria is None
        return instance

    with_version = build(jev_with_version)
    row_only = build(jev_row_only)
    assert isinstance(with_version, JevEvaluator)
    assert with_version.rule_prompt == "ROW instructions about {{input}}"
    assert with_version._model == "jev-latest"
    assert with_version._pass_threshold == 0.5
    assert with_version._jev_config == row_only._jev_config
