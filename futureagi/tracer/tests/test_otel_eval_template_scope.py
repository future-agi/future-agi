"""OTel eval tag template lookup stays inside the project's workspace or built-ins."""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.utils.otel import _get_eval_template, get_or_create_project_version

pytestmark = pytest.mark.django_db


def _eval_tag(eval_name: str, custom_eval_name: str = "tag-eval") -> list[dict]:
    return [
        {
            "eval_name": eval_name,
            "custom_eval_name": custom_eval_name,
            "mapping": {"input": "input", "output": "output"},
            "type": "OBSERVATION_SPAN_TYPE",
            "value": "llm",
        }
    ]


def _make_project(organization, workspace, name: str) -> Project:
    clear_workspace_context()
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
    )


def _create_template(
    *,
    name: str,
    organization=None,
    workspace=None,
    owner: str = OwnerChoices.USER.value,
    deleted: bool = False,
) -> EvalTemplate:
    clear_workspace_context()
    template = EvalTemplate(
        name=name,
        organization=organization,
        workspace=workspace,
        owner=owner,
        config={"type": "pass_fail", "criteria": "criteria"},
        deleted=deleted,
    )
    EvalTemplate.no_workspace_objects.bulk_create([template])
    return template


@pytest.fixture
def sibling_workspaces(organization, workspace, user):
    clear_workspace_context()
    suffix = uuid.uuid4().hex[:8]
    ws_a = Workspace.no_workspace_objects.create(
        name=f"OTel Eval Workspace A {suffix}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws_b = Workspace.no_workspace_objects.create(
        name=f"OTel Eval Workspace B {suffix}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    default_project_name = f"OTel Scope Default {suffix}"
    project_default = _make_project(organization, workspace, default_project_name)
    project_a = _make_project(organization, ws_a, f"OTel Scope A {suffix}")
    project_b = _make_project(organization, ws_b, f"OTel Scope B {suffix}")
    return SimpleNamespace(
        suffix=suffix,
        default_ws=workspace,
        ws_a=ws_a,
        ws_b=ws_b,
        project_default=project_default,
        project_a=project_a,
        project_b=project_b,
    )


def test_project_version_refuses_sibling_workspace_eval_template(
    organization, sibling_workspaces
):
    name = f"refund-policy-judge-{sibling_workspaces.suffix}"
    project_a = sibling_workspaces.project_a
    _create_template(
        name=name,
        organization=organization,
        workspace=sibling_workspaces.ws_b,
    )

    with pytest.raises(Exception, match=f"EvalTemplate '{name}' not found"):
        get_or_create_project_version(
            project_id=project_a.id,
            project_version_name="v1",
            project_version_id=None,
            eval_tags=_eval_tag(name, custom_eval_name="cross-ws-tag"),
            metadata=None,
            project_type="experiment",
        )

    configs = CustomEvalConfig.no_workspace_objects.filter(project=project_a)
    versions = ProjectVersion.no_workspace_objects.filter(project=project_a)
    assert not configs.exists()
    assert not versions.exists()


def test_default_workspace_refuses_non_default_sibling_template(
    organization, sibling_workspaces
):
    name = f"ws-b-only-eval-{sibling_workspaces.suffix}"
    _create_template(
        name=name,
        organization=organization,
        workspace=sibling_workspaces.ws_b,
    )

    with pytest.raises(ValueError, match=f"EvalTemplate '{name}' not found"):
        _get_eval_template(name, sibling_workspaces.project_default)


def test_non_default_and_default_workspace_visibility_rules(
    organization, sibling_workspaces
):
    default_name = f"default-ws-eval-{sibling_workspaces.suffix}"
    legacy_name = f"legacy-org-eval-{sibling_workspaces.suffix}"
    default_template = _create_template(
        name=default_name,
        organization=organization,
        workspace=sibling_workspaces.default_ws,
    )
    legacy_template = _create_template(
        name=legacy_name,
        organization=organization,
        workspace=None,
    )

    for hidden_name in (default_name, legacy_name):
        msg = f"EvalTemplate '{hidden_name}' not found"
        with pytest.raises(ValueError, match=msg):
            _get_eval_template(hidden_name, sibling_workspaces.project_a)

    default_project = sibling_workspaces.project_default
    found_default = _get_eval_template(default_name, default_project)
    found_legacy = _get_eval_template(legacy_name, default_project)
    assert found_default.id == default_template.id
    assert found_legacy.id == legacy_template.id


def test_shared_name_across_workspaces_resolves_only_own_workspace_template(
    organization, sibling_workspaces
):
    shared_name = f"shared-judge-{sibling_workspaces.suffix}"
    template_a = _create_template(
        name=shared_name,
        organization=organization,
        workspace=sibling_workspaces.ws_a,
    )
    earlier = timezone.now() - timedelta(minutes=5)
    template_qs = EvalTemplate.no_workspace_objects.filter(pk=template_a.pk)
    template_qs.update(created_at=earlier)
    template_b = _create_template(
        name=shared_name,
        organization=organization,
        workspace=sibling_workspaces.ws_b,
    )

    found_a = _get_eval_template(shared_name, sibling_workspaces.project_a)
    found_b = _get_eval_template(shared_name, sibling_workspaces.project_b)
    assert found_a.id == template_a.id
    assert found_b.id == template_b.id


def test_builtin_system_template_resolves_and_unscoped_variants_are_refused(
    organization, user, sibling_workspaces
):
    suffix = sibling_workspaces.suffix
    other_org = Organization.objects.create(name=f"OTel Other Org {suffix}")
    other_ws = Workspace.no_workspace_objects.create(
        name=f"OTel Other WS {suffix}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    builtin = _create_template(
        name=f"builtin-eval-{suffix}",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
    )
    denied = [
        _create_template(
            name=f"orgless-user-{suffix}",
            organization=None,
            workspace=None,
            owner=OwnerChoices.USER.value,
        ),
        _create_template(
            name=f"scoped-system-{suffix}",
            organization=None,
            workspace=sibling_workspaces.ws_b,
            owner=OwnerChoices.SYSTEM.value,
        ),
        _create_template(
            name=f"other-org-user-{suffix}",
            organization=other_org,
            workspace=other_ws,
            owner=OwnerChoices.USER.value,
        ),
        _create_template(
            name=f"other-org-system-{suffix}",
            organization=other_org,
            workspace=other_ws,
            owner=OwnerChoices.SYSTEM.value,
        ),
        _create_template(
            name=f"deleted-own-{suffix}",
            organization=organization,
            workspace=sibling_workspaces.ws_a,
            owner=OwnerChoices.USER.value,
            deleted=True,
        ),
    ]

    found = _get_eval_template(builtin.name, sibling_workspaces.project_a)
    assert found.id == builtin.id

    for template in denied:
        msg = f"EvalTemplate '{template.name}' not found"
        with pytest.raises(ValueError, match=msg):
            _get_eval_template(template.name, sibling_workspaces.project_a)


def test_ambiguous_name_within_scope_is_refused(organization, sibling_workspaces):
    project_a = sibling_workspaces.project_a
    dup_name = f"dup-own-eval-{sibling_workspaces.suffix}"
    _create_template(
        name=dup_name,
        organization=organization,
        workspace=sibling_workspaces.ws_a,
    )
    _create_template(
        name=dup_name,
        organization=organization,
        workspace=sibling_workspaces.ws_a,
    )

    dup_msg = f"More than one EvalTemplate matches name '{dup_name}'"
    with pytest.raises(ValueError, match=dup_msg):
        _get_eval_template(dup_name, project_a)

    collision_name = f"builtin-collision-{sibling_workspaces.suffix}"
    _create_template(
        name=collision_name,
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
    )
    _create_template(
        name=collision_name,
        organization=organization,
        workspace=sibling_workspaces.ws_a,
    )

    collision_msg = f"More than one EvalTemplate matches name '{collision_name}'"
    with pytest.raises(Exception, match=collision_msg):
        get_or_create_project_version(
            project_id=project_a.id,
            project_version_name="v1",
            project_version_id=None,
            eval_tags=_eval_tag(collision_name, custom_eval_name="ambiguous-tag"),
            metadata=None,
            project_type="experiment",
        )

    configs = CustomEvalConfig.no_workspace_objects.filter(project=project_a)
    assert not configs.exists()


def test_lookup_ignores_ambient_thread_workspace_context(
    organization, sibling_workspaces
):
    own_name = f"own-context-eval-{sibling_workspaces.suffix}"
    other_name = f"other-context-eval-{sibling_workspaces.suffix}"
    own_template = _create_template(
        name=own_name,
        organization=organization,
        workspace=sibling_workspaces.ws_a,
    )
    _create_template(
        name=other_name,
        organization=organization,
        workspace=sibling_workspaces.ws_b,
    )

    set_workspace_context(
        workspace=sibling_workspaces.ws_b,
        organization=organization,
    )
    try:
        found = _get_eval_template(own_name, sibling_workspaces.project_a)
        assert found.id == own_template.id
        msg = f"EvalTemplate '{other_name}' not found"
        with pytest.raises(ValueError, match=msg):
            _get_eval_template(other_name, sibling_workspaces.project_a)
    finally:
        clear_workspace_context()


def test_legacy_project_without_workspace_refuses_workspace_template(
    organization, sibling_workspaces
):
    suffix = sibling_workspaces.suffix
    legacy_project = _make_project(organization, None, f"OTel Legacy {suffix}")
    ws_template = _create_template(
        name=f"ws-only-{suffix}",
        organization=organization,
        workspace=sibling_workspaces.ws_b,
    )
    legacy_template = _create_template(
        name=f"legacy-only-{suffix}",
        organization=organization,
        workspace=None,
    )
    builtin_template = _create_template(
        name=f"legacy-builtin-{suffix}",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
    )

    msg = f"EvalTemplate '{ws_template.name}' not found"
    with pytest.raises(ValueError, match=msg):
        _get_eval_template(ws_template.name, legacy_project)

    found_legacy = _get_eval_template(legacy_template.name, legacy_project)
    found_builtin = _get_eval_template(builtin_template.name, legacy_project)
    assert found_legacy.id == legacy_template.id
    assert found_builtin.id == builtin_template.id


def test_inactive_or_mismatched_workspace_and_empty_names_are_refused(
    organization, user, sibling_workspaces
):
    suffix = sibling_workspaces.suffix
    own_template = _create_template(
        name=f"inactive-ws-eval-{suffix}",
        organization=organization,
        workspace=sibling_workspaces.ws_a,
    )
    other_org = Organization.objects.create(name=f"Mismatch Org {suffix}")
    other_ws = Workspace.no_workspace_objects.create(
        name=f"Mismatch WS {suffix}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )

    for bad_name in ("", None, 123):
        with pytest.raises(ValueError, match="not found"):
            _get_eval_template(bad_name, sibling_workspaces.project_a)

    missing_org_project = SimpleNamespace(
        organization_id=None,
        workspace=sibling_workspaces.ws_a,
    )
    with pytest.raises(ValueError, match="not found"):
        _get_eval_template(own_template.name, missing_org_project)

    mismatched_project = SimpleNamespace(
        organization_id=organization.id,
        workspace=other_ws,
    )
    with pytest.raises(ValueError, match="not found"):
        _get_eval_template(own_template.name, mismatched_project)

    ws_qs = Workspace.no_workspace_objects.filter(pk=sibling_workspaces.ws_a.pk)
    ws_qs.update(is_active=False)
    sibling_workspaces.project_a.refresh_from_db()
    with pytest.raises(ValueError, match="not found"):
        _get_eval_template(own_template.name, sibling_workspaces.project_a)

    ws_qs.update(is_active=True, deleted=True)
    sibling_workspaces.project_a.refresh_from_db()
    with pytest.raises(ValueError, match="not found"):
        _get_eval_template(own_template.name, sibling_workspaces.project_a)
