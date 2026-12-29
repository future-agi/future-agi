"""Regression tests for neutral errors on unreadable experiment eval templates."""

from uuid import uuid4

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User, Workspace
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.develop_dataset import Column, Dataset, SourceChoices
from model_hub.models.evals_metric import (
    EvalTemplate,
    OwnerChoices,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentsTable
from model_hub.views.experiments import (
    ExperimentsTableV2DetailView,
    _check_eval_entries_before_write,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def test_hidden_template_returns_identical_neutral_error_without_leaking_required_keys():
    org = Organization.objects.create(name=f"EvalScope-{uuid4().hex[:8]}")
    ws_a = Workspace.objects.create(name="WS-A", organization=org, is_default=False)
    ws_b = Workspace.objects.create(name="WS-B", organization=org, is_default=False)

    editor = User.objects.create_user(
        email=f"editor-{uuid4().hex[:8]}@example.com",
        password="TestPassword123!",
        name="Editor",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=editor,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_a,
        user=editor,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )

    ds_a = Dataset.objects.create(name="DS-A", organization=org, workspace=ws_a)
    col_a = Column.objects.create(
        name="Input",
        dataset=ds_a,
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    exp_a = ExperimentsTable.objects.create(
        name="Exp-A", dataset=ds_a, snapshot_dataset=ds_a
    )

    hidden_key = "secret_hidden_required_key"
    hidden_template = EvalTemplate.no_workspace_objects.create(
        name=f"hidden_tpl_{uuid4().hex[:6]}",
        organization=org,
        workspace=ws_b,
        owner=OwnerChoices.USER.value,
        config={"required_keys": [hidden_key], "params": {"threshold": 0.7}},
    )
    stored_config = {
        "mapping": {"output": str(col_a.id)},
        "params": {"threshold": 0.7},
    }
    stored_metric = UserEvalMetric.no_workspace_objects.create(
        name="HiddenEval",
        organization=org,
        workspace=ws_a,
        dataset=ds_a,
        template=hidden_template,
        config=stored_config,
    )
    exp_a.user_eval_template_ids.add(stored_metric)

    rf = APIRequestFactory()

    def _put_with_config(cfg):
        req = rf.put(
            f"/model-hub/experiments/v2/{exp_a.id}/",
            {
                "user_eval_metrics": [
                    {
                        "id": str(stored_metric.id),
                        "name": stored_metric.name,
                        "template_id": str(hidden_template.id),
                        "config": cfg,
                    }
                ]
            },
            format="json",
        )
        force_authenticate(req, user=editor)
        req.organization = org
        req.workspace = ws_a
        return ExperimentsTableV2DetailView.as_view()(req, experiment_id=exp_a.id)

    # 1. Missing required key on hidden template must NOT leak key name
    resp_missing = _put_with_config({"mapping": {}, "params": {"threshold": 0.7}})
    assert resp_missing.status_code == 400
    assert hidden_key not in str(resp_missing.data)

    # 2. Exact matching stored config vs wrong guessed config must yield identical neutral error
    resp_match = _put_with_config(stored_config)
    resp_wrong = _put_with_config(
        {"mapping": {hidden_key: str(col_a.id)}, "params": {"threshold": 0.1}}
    )
    assert resp_match.status_code == 400
    assert resp_wrong.status_code == 400
    assert resp_match.data == resp_wrong.data == resp_missing.data
    assert hidden_key not in str(resp_match.data)

    # 3. Positive control: readable template in ws_a still reports missing required keys
    readable_template = EvalTemplate.no_workspace_objects.create(
        name=f"readable_tpl_{uuid4().hex[:6]}",
        organization=org,
        workspace=ws_a,
        owner=OwnerChoices.USER.value,
        config={"required_keys": ["visible_key"]},
    )
    req_ok = rf.put(f"/model-hub/experiments/v2/{exp_a.id}/", {}, format="json")
    force_authenticate(req_ok, user=editor)
    req_ok.organization = org
    req_ok.workspace = ws_a

    with pytest.raises(ValueError, match="visible_key"):
        _check_eval_entries_before_write(
            [
                {
                    "name": "ReadableEval",
                    "template_id": str(readable_template.id),
                    "config": {"mapping": {}},
                }
            ],
            org,
            request=req_ok,
        )

    templates = _check_eval_entries_before_write(
        [
            {
                "name": "ReadableEval",
                "template_id": str(readable_template.id),
                "config": {"mapping": {"visible_key": str(col_a.id)}},
            }
        ],
        org,
        request=req_ok,
    )
    assert str(readable_template.id) in templates
