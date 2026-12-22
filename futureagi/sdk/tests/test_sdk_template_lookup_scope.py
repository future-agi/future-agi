"""Workspace-scoped EvalTemplate visibility tests for SDK endpoints and serializers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from rest_framework.exceptions import ValidationError

from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from sdk.serializers.eval_ci_cd import CICDEvaluationCreateSerializer
from sdk.serializers.evaluations import ConfigureEvaluationsSerializer
from sdk.views.evaluations import GetEvalsView


def _create_template(
    *,
    name: str,
    owner: str,
    organization,
    workspace,
    output: str = "score",
    deleted: bool = False,
) -> EvalTemplate:
    template = EvalTemplate.no_workspace_objects.create(
        name=name,
        owner=owner,
        organization=organization,
        workspace=workspace,
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["input"],
            "optional_keys": [],
            "output": output,
        },
    )
    EvalTemplate.all_objects.filter(pk=template.pk).update(
        organization=organization,
        workspace=workspace,
        deleted=deleted,
    )
    template.refresh_from_db()
    return template


@pytest.mark.django_db
class TestSDKTemplateLookupScope:
    def test_get_evals_matches_visible_eval_template_scope(
        self, user, organization, workspace
    ):
        secondary_ws = Workspace.objects.create(
            name="Secondary SDK WS",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        builtin = _create_template(
            name="sdk_scope_builtin",
            owner=OwnerChoices.SYSTEM.value,
            organization=None,
            workspace=None,
        )
        legacy = _create_template(
            name="sdk_scope_legacy",
            owner="user",
            organization=organization,
            workspace=None,
        )
        orgless_non_system = _create_template(
            name="sdk_scope_stray_orgless",
            owner="user",
            organization=None,
            workspace=None,
        )
        deleted_tpl = _create_template(
            name="sdk_scope_deleted",
            owner="user",
            organization=organization,
            workspace=workspace,
            deleted=True,
        )

        # Default workspace sees built-in + legacy org-level template, never stray/deleted.
        default_req = SimpleNamespace(
            user=user, organization=organization, workspace=workspace
        )
        default_resp = GetEvalsView().get(default_req)
        assert default_resp.status_code == 200
        default_names = {item["name"] for item in default_resp.data["result"]}
        assert builtin.name in default_names
        assert legacy.name in default_names
        assert orgless_non_system.name not in default_names
        assert deleted_tpl.name not in default_names

        # Non-default workspace sees built-in, but NOT default-only legacy null-workspace row.
        secondary_req = SimpleNamespace(
            user=user, organization=organization, workspace=secondary_ws
        )
        secondary_resp = GetEvalsView().get(secondary_req)
        assert secondary_resp.status_code == 200
        secondary_names = {item["name"] for item in secondary_resp.data["result"]}
        assert builtin.name in secondary_names
        assert legacy.name not in secondary_names
        assert orgless_non_system.name not in secondary_names

    def test_configure_serializer_enforces_default_and_non_default_workspace_scope(
        self, user, organization, workspace
    ):
        secondary_ws = Workspace.objects.create(
            name="Secondary Configure WS",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        legacy = _create_template(
            name="cfg_scope_legacy",
            owner="user",
            organization=organization,
            workspace=None,
        )
        stray = _create_template(
            name="cfg_scope_stray",
            owner="user",
            organization=None,
            workspace=None,
        )

        default_serializer = ConfigureEvaluationsSerializer(
            data={"eval_templates": legacy.name, "inputs": {"input": "x"}},
            context={
                "request": SimpleNamespace(
                    user=user, organization=organization, workspace=workspace
                )
            },
        )
        assert default_serializer.is_valid(), default_serializer.errors
        assert default_serializer.eval_template.pk == legacy.pk

        secondary_serializer = ConfigureEvaluationsSerializer(
            data={"eval_templates": legacy.name, "inputs": {"input": "x"}},
            context={
                "request": SimpleNamespace(
                    user=user, organization=organization, workspace=secondary_ws
                )
            },
        )
        assert not secondary_serializer.is_valid()

        stray_serializer = ConfigureEvaluationsSerializer(
            data={"eval_templates": stray.name, "inputs": {"input": "x"}},
            context={
                "request": SimpleNamespace(
                    user=user, organization=organization, workspace=workspace
                )
            },
        )
        assert not stray_serializer.is_valid()

    def test_cicd_validate_thresholds_uses_workspace_authorized_template(
        self, user, organization, workspace
    ):
        other_ws = Workspace.objects.create(
            name="Other CICD WS",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        # Another workspace has a Pass/Fail template with the same name, while the
        # active workspace has a score template. Threshold validation must inspect
        # the workspace-authorized score template and accept min_score.
        _create_template(
            name="shared_cicd_eval",
            owner="user",
            organization=organization,
            workspace=other_ws,
            output="Pass/Fail",
        )
        active_template = _create_template(
            name="shared_cicd_eval",
            owner="user",
            organization=organization,
            workspace=workspace,
            output="score",
        )

        serializer = CICDEvaluationCreateSerializer()
        thresholds = [{"eval_template": "shared_cicd_eval", "min_score": 80.0}]
        serializer._validate_thresholds(
            thresholds,
            [
                {
                    "eval_template": "shared_cicd_eval",
                    "eval_template_obj": active_template,
                }
            ],
            organization,
            baseline=None,
            workspace=workspace,
        )
        assert thresholds[0]["metric"] == "mean_score"

        # Passing min_pass_rate against the score template must still be rejected.
        with pytest.raises(ValidationError):
            serializer._validate_thresholds(
                [{"eval_template": "shared_cicd_eval", "min_pass_rate": 80.0}],
                [
                    {
                        "eval_template": "shared_cicd_eval",
                        "eval_template_obj": active_template,
                    }
                ],
                organization,
                baseline=None,
                workspace=workspace,
            )
