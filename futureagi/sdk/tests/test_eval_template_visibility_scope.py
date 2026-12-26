"""Tests for eval template workspace visibility in standalone and prompt runs."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from accounts.models import Organization, User, Workspace
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views.prompt_template import PromptTemplateViewSet
from sdk.views.evaluations import StandaloneEvalView_v2


class _ResolvedSentinel(BaseException):
    """Raised once EvalTemplate lookup succeeds to stop before external calls."""


def _make_scoped_eval_templates():
    prefix = uuid.uuid4().hex[:8]
    org_a = Organization.objects.create(name=f"EvalScope Org A {prefix}")
    org_b = Organization.objects.create(name=f"EvalScope Org B {prefix}")
    user = User.objects.create_user(
        email=f"evalscope-{prefix}@example.com",
        password="test-password-123!",
        organization=org_a,
        is_active=True,
    )
    default_ws = Workspace.objects.create(
        name=f"Default WS {prefix}",
        organization=org_a,
        is_default=True,
        created_by=user,
    )
    sibling_ws = Workspace.objects.create(
        name=f"Sibling WS {prefix}",
        organization=org_a,
        is_default=False,
        created_by=user,
    )
    other_ws = Workspace.objects.create(
        name=f"Other Org WS {prefix}",
        organization=org_b,
        is_default=True,
        created_by=user,
    )
    templates = {}
    for index, (key, org, ws, owner, deleted) in enumerate(
        [
            ("own", org_a, default_ws, "user", False),
            ("sibling", org_a, sibling_ws, "user", False),
            ("foreign_org", org_b, other_ws, "user", False),
            ("builtin", None, None, "system", False),
            ("orgless_user", None, None, "user", False),
            ("scoped_system", None, sibling_ws, "system", False),
            ("deleted", org_a, default_ws, "user", True),
            ("legacy", org_a, None, "user", False),
        ]
    ):
        templates[key] = EvalTemplate.no_workspace_objects.create(
            name=f"{prefix}-{key}",
            organization=org,
            workspace=ws,
            owner=owner,
            eval_id=9876500 + index,
            config={},
            criteria="synthetic eval criteria",
            deleted=deleted,
        )
    return org_a, user, default_ws, sibling_ws, templates


@pytest.mark.django_db
class TestStandaloneEvalTemplateVisibility:
    @pytest.mark.parametrize(
        "template_key,use_sibling_ws",
        [
            ("sibling", False),
            ("foreign_org", False),
            ("orgless_user", False),
            ("scoped_system", False),
            ("deleted", False),
            ("legacy", True),
        ],
    )
    def test_refuses_templates_outside_active_scope(self, template_key, use_sibling_ws):
        org_a, user, default_ws, sibling_ws, templates = _make_scoped_eval_templates()
        active_ws = sibling_ws if use_sibling_ws else default_ws
        tpl = templates[template_key]
        request = SimpleNamespace(
            user=user,
            organization=org_a,
            workspace=active_ws,
            validated_data={"eval_name": tpl.name, "inputs": {}, "config": {}},
        )
        with patch(
            "sdk.views.evaluations.ConfigureEvaluationsSerializer"
        ) as serializer_cls:
            response = StandaloneEvalView_v2()._run_new_eval(request, org_a)

        assert response.status_code == 400
        assert response.data["code"] == "eval_not_found"
        serializer_cls.assert_not_called()

    @pytest.mark.parametrize("template_key", ["own", "builtin", "legacy"])
    def test_resolves_templates_in_default_workspace_scope(self, template_key):
        org_a, user, default_ws, _sibling_ws, templates = _make_scoped_eval_templates()
        tpl = templates[template_key]
        request = SimpleNamespace(
            user=user,
            organization=org_a,
            workspace=default_ws,
            validated_data={"eval_name": tpl.name, "inputs": {}, "config": {}},
        )
        captured = {}

        def _fake_serializer(*_args, **kwargs):
            captured["eval_template"] = kwargs["context"]["eval_template"]
            mock_ser = MagicMock()
            mock_ser.is_valid.return_value = False
            mock_ser.errors = {"inputs": ["stop"]}
            return mock_ser

        with patch(
            "sdk.views.evaluations.ConfigureEvaluationsSerializer",
            side_effect=_fake_serializer,
        ):
            StandaloneEvalView_v2()._run_new_eval(request, org_a)

        assert captured["eval_template"].id == tpl.id


@pytest.mark.django_db
class TestPromptRunEvalTemplateVisibility:
    @pytest.mark.parametrize(
        "template_key,use_sibling_ws",
        [
            ("sibling", False),
            ("foreign_org", False),
            ("orgless_user", False),
            ("scoped_system", False),
            ("deleted", False),
            ("legacy", True),
        ],
    )
    def test_refuses_templates_outside_prompt_workspace_scope(
        self, template_key, use_sibling_ws
    ):
        org_a, _user, default_ws, sibling_ws, templates = _make_scoped_eval_templates()
        active_ws = sibling_ws if use_sibling_ws else default_ws
        tpl = templates[template_key]
        prompt_tpl = SimpleNamespace(organization_id=org_a.id, workspace=active_ws)
        evaluation = SimpleNamespace(eval_template=tpl, prompt_template=prompt_tpl)

        value, payload = PromptTemplateViewSet().run_evaluation(
            evaluation,
            "synthetic response",
            [],
            {},
            org_a.id,
            template=prompt_tpl,
        )

        assert value is None
        assert payload["failure"] is True
        assert payload["reason"] == "Invalid Evaluation ID"

    @pytest.mark.parametrize("template_key", ["own", "builtin", "legacy"])
    def test_resolves_templates_in_prompt_default_workspace_scope(self, template_key):
        org_a, _user, default_ws, _sibling_ws, templates = _make_scoped_eval_templates()
        tpl = templates[template_key]
        prompt_tpl = SimpleNamespace(organization_id=org_a.id, workspace=default_ws)
        evaluation = SimpleNamespace(eval_template=tpl, prompt_template=prompt_tpl)

        with (
            patch(
                "evaluations.engine.version_switch.build_from_version_enabled",
                side_effect=_ResolvedSentinel(),
            ),
            pytest.raises(_ResolvedSentinel),
        ):
            PromptTemplateViewSet().run_evaluation(
                evaluation,
                "synthetic response",
                [],
                {},
                org_a.id,
                template=prompt_tpl,
            )

    @pytest.mark.parametrize("template_key", ["own", "builtin", "legacy"])
    def test_resolves_bound_templates_for_prompt_without_workspace(self, template_key):
        org_a, _user, _default_ws, _sibling_ws, templates = (
            _make_scoped_eval_templates()
        )
        tpl = templates[template_key]
        prompt_tpl = SimpleNamespace(organization_id=org_a.id, workspace=None)
        evaluation = SimpleNamespace(eval_template=tpl, prompt_template=prompt_tpl)

        with (
            patch(
                "evaluations.engine.version_switch.build_from_version_enabled",
                side_effect=_ResolvedSentinel(),
            ),
            pytest.raises(_ResolvedSentinel),
        ):
            PromptTemplateViewSet().run_evaluation(
                evaluation,
                "synthetic response",
                [],
                {},
                org_a.id,
                template=prompt_tpl,
            )

    @pytest.mark.parametrize(
        "template_key",
        ["sibling", "foreign_org", "orgless_user", "scoped_system", "deleted"],
    )
    def test_refuses_unbindable_templates_for_prompt_without_workspace(
        self, template_key
    ):
        org_a, _user, _default_ws, _sibling_ws, templates = (
            _make_scoped_eval_templates()
        )
        tpl = templates[template_key]
        prompt_tpl = SimpleNamespace(organization_id=org_a.id, workspace=None)
        evaluation = SimpleNamespace(eval_template=tpl, prompt_template=prompt_tpl)

        value, payload = PromptTemplateViewSet().run_evaluation(
            evaluation,
            "synthetic response",
            [],
            {},
            org_a.id,
            template=prompt_tpl,
        )

        assert value is None
        assert payload["failure"] is True
        assert payload["reason"] == "Invalid Evaluation ID"

    def test_refuses_own_template_in_inactive_default_workspace_without_workspace(self):
        org_a, _user, default_ws, _sibling_ws, templates = _make_scoped_eval_templates()
        Workspace.objects.filter(pk=default_ws.pk).update(is_active=False)
        tpl = templates["own"]
        prompt_tpl = SimpleNamespace(organization_id=org_a.id, workspace=None)
        evaluation = SimpleNamespace(eval_template=tpl, prompt_template=prompt_tpl)

        value, payload = PromptTemplateViewSet().run_evaluation(
            evaluation,
            "synthetic response",
            [],
            {},
            org_a.id,
            template=prompt_tpl,
        )

        assert value is None
        assert payload["reason"] == "Invalid Evaluation ID"

    @pytest.mark.parametrize("template_key", ["own", "legacy"])
    def test_refuses_org_templates_for_orgless_prompt_without_workspace(
        self, template_key
    ):
        org_a, _user, _default_ws, _sibling_ws, templates = (
            _make_scoped_eval_templates()
        )
        tpl = templates[template_key]
        prompt_tpl = SimpleNamespace(organization_id=None, workspace=None)
        evaluation = SimpleNamespace(eval_template=tpl, prompt_template=prompt_tpl)

        value, payload = PromptTemplateViewSet().run_evaluation(
            evaluation,
            "synthetic response",
            [],
            {},
            org_a.id,
            template=prompt_tpl,
        )

        assert value is None
        assert payload["reason"] == "Invalid Evaluation ID"
