import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

from model_hub.views.eval_runner import EvaluationRunner


def _make_template(*, eval_type_id, org_id, ws_id, model="gpt-4o-mini"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Stored Eval Template",
        eval_type_id=eval_type_id,
        organization=SimpleNamespace(id=org_id),
        organization_id=org_id,
        workspace=SimpleNamespace(id=ws_id),
        workspace_id=ws_id,
        config={
            "eval_type_id": eval_type_id,
            "model": model,
            "provider": "openai",
            "rule_prompt": "Grade {{output}}",
            "system_prompt": "",
            "output": "Pass/Fail",
            "tools": [],
        },
        choice_scores=None,
        choices=None,
        pass_threshold=None,
        model=model,
        criteria="Grade {{output}}",
        description="",
    )


class TestEvaluationRunnerCallerTenantScope:
    def test_map_fields_does_not_adopt_template_org_or_workspace(self):
        template_org_id = uuid.uuid4()
        template_ws_id = uuid.uuid4()
        template = _make_template(
            eval_type_id="CustomPromptEvaluator",
            org_id=template_org_id,
            ws_id=template_ws_id,
        )

        runner = EvaluationRunner(
            user_eval_metric_id=None,
            is_only_eval=True,
            format_output=True,
            organization_id=None,
            workspace_id=None,
        )
        runner.futureagi_eval = False
        runner._prepare_template = lambda tpl: tpl
        runner._get_effective_eval_config = lambda: template.config

        runner.map_fields([], [], eval_template=template)

        assert runner.organization_id is None
        assert runner.workspace_id is None

    def test_format_output_does_not_adopt_template_org_or_workspace(self):
        template_org_id = uuid.uuid4()
        template_ws_id = uuid.uuid4()
        template = _make_template(
            eval_type_id="CustomPromptEvaluator",
            org_id=template_org_id,
            ws_id=template_ws_id,
        )

        runner = EvaluationRunner(
            user_eval_metric_id=None,
            is_only_eval=True,
            format_output=True,
            organization_id=None,
            workspace_id=None,
        )
        runner._prepare_template = lambda tpl: tpl

        runner.format_output({"output": "Pass", "reason": "ok"}, eval_template=template)

        assert runner.organization_id is None
        assert runner.workspace_id is None

    def test_agent_evaluator_config_uses_caller_org_and_workspace_not_template(self):
        caller_org_id = uuid.uuid4()
        caller_ws_id = uuid.uuid4()
        template_org_id = uuid.uuid4()
        template_ws_id = uuid.uuid4()
        template = _make_template(
            eval_type_id="AgentEvaluator",
            org_id=template_org_id,
            ws_id=template_ws_id,
        )

        runner = EvaluationRunner(
            user_eval_metric_id=None,
            is_only_eval=True,
            format_output=True,
            organization_id=caller_org_id,
            workspace_id=caller_ws_id,
        )
        runner.eval_template = template
        runner.user_eval_metric = None
        runner._get_effective_eval_config = lambda: template.config
        runner._get_api_key = MagicMock(return_value="test-key")

        config = runner._prepare_eval_config({}, model="gpt-4o-mini")

        assert config["organization_id"] == str(caller_org_id)
        assert config["workspace_id"] == str(caller_ws_id)
        assert config["organization_id"] != str(template_org_id)
        assert config["workspace_id"] != str(template_ws_id)

    def test_custom_prompt_evaluator_resolves_api_key_in_caller_tenant_not_template(
        self,
    ):
        caller_org_id = uuid.uuid4()
        caller_ws_id = uuid.uuid4()
        template_org_id = uuid.uuid4()
        template_ws_id = uuid.uuid4()
        template = _make_template(
            eval_type_id="CustomPromptEvaluator",
            org_id=template_org_id,
            ws_id=template_ws_id,
        )

        runner = EvaluationRunner(
            user_eval_metric_id=None,
            is_only_eval=True,
            format_output=True,
            organization_id=caller_org_id,
            workspace_id=caller_ws_id,
        )
        runner.eval_template = template
        runner.user_eval_metric = None
        runner._get_effective_eval_config = lambda: template.config
        runner._get_api_key = MagicMock(return_value="caller-api-key")

        config = runner._prepare_eval_config({}, model="gpt-4o-mini")

        assert config["api_key"] == "caller-api-key"
        runner._get_api_key.assert_called_once_with(
            "gpt-4o-mini",
            organization_id=caller_org_id,
            workspace_id=caller_ws_id,
        )

    def test_agent_evaluator_explicit_none_caller_does_not_adopt_config_tenant(self):
        stored_org_id = uuid.uuid4()
        stored_ws_id = uuid.uuid4()
        template = _make_template(
            eval_type_id="AgentEvaluator",
            org_id=uuid.uuid4(),
            ws_id=uuid.uuid4(),
        )

        runner = EvaluationRunner(
            user_eval_metric_id=None,
            is_only_eval=True,
            format_output=True,
            organization_id=None,
            workspace_id=None,
        )
        runner.eval_template = template
        runner.user_eval_metric = None
        runner._get_effective_eval_config = lambda: template.config
        runner._get_api_key = MagicMock(return_value="test-key")

        config = runner._prepare_eval_config(
            {
                "organization_id": str(stored_org_id),
                "workspace_id": str(stored_ws_id),
            },
            model="gpt-4o-mini",
        )

        assert config["organization_id"] is None
        assert config["workspace_id"] is None

    def test_custom_prompt_evaluator_explicit_none_caller_does_not_adopt_config_tenant(
        self,
    ):
        stored_org_id = uuid.uuid4()
        stored_ws_id = uuid.uuid4()
        template = _make_template(
            eval_type_id="CustomPromptEvaluator",
            org_id=uuid.uuid4(),
            ws_id=uuid.uuid4(),
        )

        runner = EvaluationRunner(
            user_eval_metric_id=None,
            is_only_eval=True,
            format_output=True,
            organization_id=None,
            workspace_id=None,
        )
        runner.eval_template = template
        runner.user_eval_metric = None
        runner._get_effective_eval_config = lambda: template.config
        runner._get_api_key = MagicMock(return_value="caller-api-key")

        runner._prepare_eval_config(
            {
                "organization_id": str(stored_org_id),
                "workspace_id": str(stored_ws_id),
            },
            model="gpt-4o-mini",
        )

        runner._get_api_key.assert_called_once_with(
            "gpt-4o-mini",
            organization_id=None,
            workspace_id=None,
        )

    def test_uninitialized_runner_falls_back_to_config_tenant_not_template(self):
        caller_org_id = uuid.uuid4()
        caller_ws_id = uuid.uuid4()
        template = _make_template(
            eval_type_id="CustomPromptEvaluator",
            org_id=uuid.uuid4(),
            ws_id=uuid.uuid4(),
        )

        runner = EvaluationRunner.__new__(EvaluationRunner)
        runner.user_eval_metric = None
        runner.user_eval_metric_id = None
        runner.eval_template = template
        runner.futureagi_eval = False
        runner._get_effective_eval_config = lambda: template.config
        runner._get_api_key = MagicMock(return_value="caller-api-key")

        config = runner._prepare_eval_config(
            {
                "organization_id": str(caller_org_id),
                "workspace_id": str(caller_ws_id),
            },
            model="gpt-4o-mini",
        )

        assert config["api_key"] == "caller-api-key"
        runner._get_api_key.assert_called_once_with(
            "gpt-4o-mini",
            organization_id=str(caller_org_id),
            workspace_id=str(caller_ws_id),
        )
