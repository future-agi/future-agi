"""Tests refusing composite evaluators on single-evaluator update routes."""

import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import Organization, Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
)
from model_hub.services.eval_template_as_of import COMPOSITE
from tfc.utils.error_codes import get_error_message

pytestmark = pytest.mark.django_db

_LEGACY_UPDATE_URL = "/model-hub/update-eval-template/"
_NOT_FOUND_MESSAGE = (
    "Eval template not found or cannot be edited (system templates are read-only)."
)
_EXPECTED_REFUSAL = (
    "Composite evaluators cannot be updated on this route. "
    "Update them through the composite evaluator endpoint instead."
)


def _update_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/update/"


def _live_versions(template_id):
    return list(
        EvalTemplateVersion.objects.filter(
            eval_template_id=template_id, deleted=False
        ).order_by("version_number")
    )


def _assert_composite_refusal(response):
    assert response.status_code == 400, response.data
    assert response.data["status"] is False
    assert response.data["code"] == "invalid"
    assert "\n" not in _EXPECTED_REFUSAL and "\r" not in _EXPECTED_REFUSAL
    assert len(_EXPECTED_REFUSAL.encode("utf-16-le")) // 2 <= 240
    for field in ("message", "detail", "error", "result"):
        assert response.data[field] == _EXPECTED_REFUSAL


def _create_composite(
    organization,
    workspace,
    user,
    *,
    name=None,
    visible_ui=True,
    with_version=True,
):
    suffix = uuid.uuid4().hex[:8]
    composite = EvalTemplate.no_workspace_objects.create(
        name=name or f"composite-refusal-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type=COMPOSITE,
        description="Initial composite description",
        eval_tags=["composite"],
        config={},
        criteria="",
        model="",
        pass_threshold=0.5,
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        composite_child_axis="pass_fail",
        visible_ui=visible_ui,
    )
    v1 = None
    if with_version:
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=composite,
            config_snapshot={"children": []},
            criteria="",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
    return composite, v1


def _create_scoped_composite_case(case, organization, workspace, user):
    suffix = uuid.uuid4().hex[:8]
    if case == "other_org":
        other_org = Organization.objects.create(name=f"Other Org {suffix}")
        other_ws = Workspace.objects.create(
            name=f"Other WS {suffix}",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        composite, _ = _create_composite(
            other_org, other_ws, user, name=f"other-org-comp-{suffix}"
        )
        EvalTemplate.no_workspace_objects.filter(id=composite.id).update(
            organization=other_org, workspace=other_ws
        )
        composite.refresh_from_db()
        assert composite.organization_id == other_org.id
        return composite
    if case == "other_workspace":
        other_ws = Workspace.objects.create(
            name=f"Sibling WS {suffix}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        composite, _ = _create_composite(
            organization, other_ws, user, name=f"other-ws-comp-{suffix}"
        )
        EvalTemplate.no_workspace_objects.filter(id=composite.id).update(
            workspace=other_ws
        )
        composite.refresh_from_db()
        assert composite.workspace_id == other_ws.id
        return composite
    if case == "soft_deleted":
        composite, _ = _create_composite(
            organization, workspace, user, name=f"deleted-comp-{suffix}"
        )
        EvalTemplate.no_workspace_objects.filter(id=composite.id).update(deleted=True)
        composite.refresh_from_db()
        assert composite.deleted is True
        return composite
    if case == "system_owned":
        composite = EvalTemplate.no_workspace_objects.create(
            name=f"system-comp-{suffix}",
            organization=None,
            workspace=None,
            owner=OwnerChoices.SYSTEM.value,
            template_type=COMPOSITE,
            config={},
            visible_ui=True,
        )
        EvalTemplate.no_workspace_objects.filter(id=composite.id).update(
            organization=None, workspace=None
        )
        composite.refresh_from_db()
        assert composite.organization_id is None
        assert composite.workspace_id is None
        return composite
    raise AssertionError(f"Unknown case: {case}")


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "new-comp-name"},
        {"description": "updated"},
        {"tags": ["t2"]},
        {},
    ],
)
def test_put_update_refuses_composite_metadata_only_payloads(
    auth_client, organization, workspace, user, payload
):
    composite, v1 = _create_composite(organization, workspace, user)
    original_name = composite.name
    original_updated_at = composite.updated_at

    response = auth_client.put(_update_url(composite.id), payload, format="json")

    _assert_composite_refusal(response)
    fresh = EvalTemplate.no_workspace_objects.get(id=composite.id)
    assert fresh.name == original_name
    assert fresh.description == "Initial composite description"
    assert fresh.eval_tags == ["composite"]
    assert fresh.updated_at == original_updated_at
    assert [v.id for v in _live_versions(composite.id)] == [v1.id]


def test_put_update_refuses_composite_publish_from_hidden(
    auth_client, organization, workspace, user
):
    composite, v1 = _create_composite(organization, workspace, user, visible_ui=False)
    original_updated_at = composite.updated_at

    response = auth_client.put(
        _update_url(composite.id), {"publish": True}, format="json"
    )

    _assert_composite_refusal(response)
    fresh = EvalTemplate.no_workspace_objects.get(id=composite.id)
    assert fresh.visible_ui is False
    assert fresh.updated_at == original_updated_at
    assert [v.id for v in _live_versions(composite.id)] == [v1.id]


def test_composite_refusals_take_no_row_lock_and_perform_no_writes(
    auth_client, organization, workspace, user
):
    composite, _ = _create_composite(organization, workspace, user)
    template_table = EvalTemplate._meta.db_table
    protected_tables = (
        template_table,
        EvalTemplateVersion._meta.db_table,
        CompositeEvalChild._meta.db_table,
    )
    calls = [
        ("put", _update_url(composite.id), {"pass_threshold": 0.85}),
        ("put", _update_url(composite.id), {"description": "x"}),
        (
            "post",
            _LEGACY_UPDATE_URL,
            {"eval_template_id": str(composite.id), "description": "x"},
        ),
    ]

    for method, url, payload in calls:
        with CaptureQueriesContext(connection) as ctx:
            response = getattr(auth_client, method)(url, payload, format="json")

        _assert_composite_refusal(response)
        sqls = [q["sql"] for q in ctx.captured_queries]
        assert not any("for update" in sql.lower() for sql in sqls), sqls
        for sql in sqls:
            stripped = sql.lstrip().upper()
            if stripped.startswith(("INSERT", "UPDATE", "DELETE")):
                for table in protected_tables:
                    assert table not in sql, f"Unexpected write to {table}: {sql}"
        template_selects = [
            sql
            for sql in sqls
            if sql.lstrip().upper().startswith("SELECT") and template_table in sql
        ]
        assert len(template_selects) == 1, template_selects


def test_put_update_refuses_null_workspace_legacy_composite_in_default_workspace_and_404s_in_non_default(
    auth_client, organization, workspace, user
):
    composite, v1 = _create_composite(organization, workspace, user)
    EvalTemplate.no_workspace_objects.filter(id=composite.id).update(workspace=None)
    composite.refresh_from_db()
    assert composite.workspace_id is None
    original_updated_at = composite.updated_at

    # Default workspace sees legacy null-workspace rows -> refused with 400.
    for payload in ({"description": "x"}, {"pass_threshold": 0.85}):
        response = auth_client.put(_update_url(composite.id), payload, format="json")
        _assert_composite_refusal(response)

    fresh = EvalTemplate.no_workspace_objects.get(id=composite.id)
    assert fresh.description == "Initial composite description"
    assert fresh.pass_threshold == 0.5
    assert fresh.updated_at == original_updated_at
    assert [v.id for v in _live_versions(composite.id)] == [v1.id]

    # Non-default workspace must not see null-workspace rows -> 404.
    non_default_ws = Workspace.objects.create(
        name=f"NonDefault WS {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    auth_client.set_workspace(non_default_ws)
    try:
        for payload in ({"description": "x"}, {"pass_threshold": 0.85}):
            response = auth_client.put(
                _update_url(composite.id), payload, format="json"
            )
            assert response.status_code == 404, response.data
            assert response.data["message"] == _NOT_FOUND_MESSAGE
    finally:
        auth_client.set_workspace(workspace)


def test_single_update_routes_refuse_composite_with_zero_versions(
    auth_client, organization, workspace, user
):
    composite, _ = _create_composite(organization, workspace, user, with_version=False)
    assert _live_versions(composite.id) == []
    original_updated_at = composite.updated_at

    put_resp = auth_client.put(
        _update_url(composite.id), {"pass_threshold": 0.9}, format="json"
    )
    _assert_composite_refusal(put_resp)

    legacy_resp = auth_client.post(
        _LEGACY_UPDATE_URL,
        {"eval_template_id": str(composite.id), "criteria": "edited"},
        format="json",
    )
    _assert_composite_refusal(legacy_resp)

    fresh = EvalTemplate.no_workspace_objects.get(id=composite.id)
    assert fresh.pass_threshold == 0.5
    assert fresh.criteria == ""
    assert fresh.updated_at == original_updated_at
    assert _live_versions(composite.id) == []


@pytest.mark.parametrize(
    "payload",
    [
        {"pass_threshold": 0.85},
        {"description": "x"},
    ],
)
@pytest.mark.parametrize(
    "case",
    ["other_org", "other_workspace", "soft_deleted", "system_owned"],
)
def test_pin_put_update_tenancy_and_visibility_precede_composite_refusal(
    auth_client, organization, workspace, user, payload, case
):
    composite = _create_scoped_composite_case(case, organization, workspace, user)

    response = auth_client.put(_update_url(composite.id), payload, format="json")

    assert response.status_code == 404, response.data
    assert response.data["message"] == _NOT_FOUND_MESSAGE


@pytest.mark.parametrize(
    "case",
    ["other_org", "other_workspace", "soft_deleted", "system_owned"],
)
def test_pin_legacy_post_update_tenancy_and_visibility_precede_composite_refusal(
    auth_client, organization, workspace, user, case
):
    composite = _create_scoped_composite_case(case, organization, workspace, user)

    response = auth_client.post(
        _LEGACY_UPDATE_URL,
        {"eval_template_id": str(composite.id), "description": "x"},
        format="json",
    )

    assert response.status_code == 400, response.data
    assert response.data["message"] == get_error_message("MISSING_EVAL_TEMPLATE")
    assert response.data["message"] != _EXPECTED_REFUSAL


@pytest.mark.parametrize(
    "payload",
    [
        {"is_draft": True, "publish": True},
        {"pass_threshold": 1.5},
        {"not_a_real_field": True},
    ],
)
def test_pin_put_update_schema_validation_precedes_composite_refusal(
    auth_client, organization, workspace, user, payload
):
    composite, _ = _create_composite(organization, workspace, user)

    response = auth_client.put(_update_url(composite.id), payload, format="json")

    assert response.status_code == 400, response.data
    assert response.data["message"] != _EXPECTED_REFUSAL
