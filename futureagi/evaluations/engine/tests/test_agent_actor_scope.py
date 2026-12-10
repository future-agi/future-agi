"""An agent eval's tool scope comes from the acting user and the template."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from evaluations.engine.instance import create_eval_instance
from evaluations.engine.runner import EvalRequest, run_eval

FOREIGN = {
    "user_id": "foreign-user",
    "organization_id": "foreign-org",
    "workspace_id": "foreign-workspace",
}


class _Capture:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class _Stop(Exception):
    pass


def _template(org, workspace):
    return SimpleNamespace(
        config={
            "eval_type_id": "AgentEvaluator",
            "rule_prompt": "Check it",
            "output": "Pass/Fail",
        },
        choice_scores={},
        choices=[],
        pass_threshold=0.5,
        organization=org,
        workspace=workspace,
    )


def _build(template, config=None, **kwargs):
    with patch(
        "evaluations.engine.version_switch.build_from_version_enabled",
        return_value=False,
    ):
        instance, _ = create_eval_instance(
            eval_class=_Capture,
            eval_template=template,
            config=dict(config or {}),
            **kwargs,
        )
    return instance.kwargs


class TestCreateEvalInstanceIdentity:
    def test_config_identity_is_replaced_by_actor_and_template(self):
        org = SimpleNamespace(id=uuid.uuid4())
        ws = SimpleNamespace(id=uuid.uuid4())

        got = _build(_template(org, ws), dict(FOREIGN), actor_user_id="actor")

        assert got["user_id"] == "actor"
        assert got["organization_id"] == str(org.id)
        assert got["workspace_id"] == str(ws.id)

    def test_foreign_user_id_without_actor_gives_no_user(self):
        org = SimpleNamespace(id=uuid.uuid4())
        ws = SimpleNamespace(id=uuid.uuid4())

        got = _build(_template(org, ws), dict(FOREIGN))

        assert got["user_id"] is None

    def test_binding_overrides_cannot_set_the_user(self):
        org = SimpleNamespace(id=uuid.uuid4())
        ws = SimpleNamespace(id=uuid.uuid4())

        got = _build(
            _template(org, ws),
            runtime_config={"run_config": {"user_id": "foreign-user"}},
            actor_user_id="actor",
        )

        assert got["user_id"] == "actor"


class TestRequestCarriesTheActor:
    def test_eval_request_user_reaches_the_instance(self):
        template = _template(None, None)
        template.name = "agent eval"
        seen = {}

        def capture(**kwargs):
            seen.update(kwargs)
            raise _Stop

        with (
            patch(
                "evaluations.engine.version_switch.build_from_version_enabled",
                return_value=False,
            ),
            patch("evaluations.engine.runner.get_eval_class", return_value=_Capture),
            patch("evaluations.engine.runner.create_eval_instance", capture),
            pytest.raises(_Stop),
        ):
            run_eval(
                EvalRequest(eval_template=template, inputs={}, user_id="request-user")
            )

        assert seen["actor_user_id"] == "request-user"

    def test_playground_run_passes_the_authenticated_user(self):
        from model_hub.views.utils import evals

        runners = []

        class _Runner:
            def __init__(self, *args, **kwargs):
                runners.append(self)

            def _create_eval_instance(self, **kwargs):
                raise _Stop

        template = SimpleNamespace(
            id=uuid.uuid4(),
            config={"eval_type_id": "AgentEvaluator"},
            eval_type="llm",
        )
        user = SimpleNamespace(id=uuid.uuid4())
        with (
            patch(
                "evaluations.engine.version_switch.build_from_version_enabled",
                return_value=False,
            ),
            patch(
                "model_hub.services.eval_template_as_of.is_template_version_copy",
                return_value=True,
            ),
            patch.object(evals, "EvaluationRunner", _Runner),
        ):
            try:
                evals.run_eval_func(
                    {}, {}, template, SimpleNamespace(id=uuid.uuid4()), user=user
                )
            except Exception:
                pass

        assert runners[0].actor_user_id == user.id


@pytest.mark.django_db
class TestForeignUserGetsNoScope:
    def _foreign_member(self):
        from accounts.models.organization import Organization
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import Workspace
        from tfc.constants.levels import Level

        other_org = Organization.objects.create(name="Other Organization")
        other = User.objects.create_user(
            email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other User",
            organization=other_org,
        )
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=other,
            organization=other_org,
            defaults={"role": "Owner", "level": Level.OWNER, "is_active": True},
        )
        Workspace.objects.create(
            name="Other Workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=other,
        )
        return other

    def test_other_workspace_member_posting_a_foreign_user_id(
        self, organization, user, workspace
    ):
        other = self._foreign_member()
        template = _template(organization, workspace)

        got = _build(
            template, {"user_id": str(user.id)}, actor_user_id=str(other.id)
        )
        from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

        context = AgentEvaluator(rule_prompt="x", **_agent_kwargs(got))
        context = context._build_tool_context()

        assert context.user is None
        assert context.organization is None
        assert context.workspace is None

    def test_template_workspace_member_gets_the_scope(
        self, organization, user, workspace
    ):
        from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

        got = _build(
            _template(organization, workspace), {}, actor_user_id=str(user.id)
        )

        context = AgentEvaluator(rule_prompt="x", **_agent_kwargs(got))
        context = context._build_tool_context()

        assert context.user == user
        assert context.workspace == workspace


@pytest.mark.django_db
def test_same_org_member_without_workspace_access_gets_no_scope(
    organization, user, workspace
):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
    from tfc.constants.levels import Level

    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Org Member",
        organization=organization,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={"role": "Member", "level": Level.MEMBER, "is_active": True},
    )

    got = _build(
        _template(organization, workspace), {}, actor_user_id=str(member.id)
    )
    context = AgentEvaluator(
        rule_prompt="x", **_agent_kwargs(got)
    )._build_tool_context()

    assert context.user is None
    assert context.organization is None
    assert context.workspace is None


def _sdk_request(monkeypatch, run_sdk):
    from sdk.utils import evaluations

    captured = {}

    def fake_run_eval(request):
        captured["request"] = request
        raise _Stop

    monkeypatch.setattr(
        evaluations,
        "_log_and_deduct_cost_for_standalone_eval",
        lambda *a, **kw: SimpleNamespace(config="{}", status="processing"),
    )
    monkeypatch.setattr("evaluations.engine.run_eval", fake_run_eval)
    monkeypatch.setattr(
        "evaluations.engine.version_switch.build_from_version_enabled",
        lambda: False,
    )
    try:
        run_sdk(evaluations)
    except Exception:
        pass
    return captured["request"]


def test_sdk_standalone_eval_runs_as_the_authenticated_user(monkeypatch):
    template = SimpleNamespace(
        id="template-id",
        name="Template",
        config={"eval_type_id": "AgentEvaluator", "output": "Pass/Fail"},
    )
    user = SimpleNamespace(id="user-id", organization=SimpleNamespace(id="org-id"))

    request = _sdk_request(
        monkeypatch,
        lambda sdk: sdk._run_eval(
            eval_template=template,
            inputs={},
            model="turing_flash",
            user=user,
            workspace=SimpleNamespace(id="workspace-id"),
            eval_config={},
        ),
    )

    assert request.user_id == "user-id"


def test_sdk_protect_eval_runs_as_the_authenticated_user(monkeypatch):
    template = SimpleNamespace(
        id="template-id",
        name="Protect",
        config={"eval_type_id": "AgentEvaluator", "required_keys": []},
    )
    user = SimpleNamespace(id="user-id", organization=SimpleNamespace(id="org-id"))
    monkeypatch.setattr(
        "sdk.utils.evaluations.EvalTemplate",
        SimpleNamespace(
            no_workspace_objects=SimpleNamespace(get=lambda **kw: template)
        ),
    )
    monkeypatch.setattr(
        "sdk.utils.evaluations._evaluation_organization",
        lambda u: SimpleNamespace(id="org-id"),
    )

    request = _sdk_request(
        monkeypatch,
        lambda sdk: sdk._run_protect(
            {"input": "x"}, {}, False, "eval-id", user, "sdk-uuid"
        ),
    )

    assert request.user_id == "user-id"


def _agent_kwargs(got):
    return {k: got[k] for k in ("user_id", "organization_id", "workspace_id")}
