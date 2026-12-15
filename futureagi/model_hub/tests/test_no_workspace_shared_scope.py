"""Unit tests for explicit-organization shared model-hub, prompt, and AI tool scoping."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db.models import Q
from django.http import Http404

from ai_tools.base import ToolContext, ToolResult
from ai_tools.tools.context.search import _owner_scope
from ai_tools.tools.evaluations.evaluate_with_agent import _source_is_visible
from ai_tools.tools.web.kb_search import KBSearchInput, kb_visible_to_context
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from model_hub.services.prompt_metrics import _get_prompt_template_for_metrics
from model_hub.utils.workspace_scope import (
    _resolve_scope,
    request_workspace_filter,
    request_workspace_or_org_filter,
    scoped_optimize_dataset_queryset,
    workspace_filter,
)
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)


from dataclasses import dataclass


@dataclass(frozen=True)
class _FakeOrg:
    id: uuid.UUID
    pk: uuid.UUID


@dataclass(frozen=True)
class _FakeWs:
    id: uuid.UUID
    pk: uuid.UUID
    organization: _FakeOrg
    organization_id: uuid.UUID
    is_default: bool = False


def _make_org(pk):
    return _FakeOrg(id=pk, pk=pk)


def _make_ws(pk, org, *, is_default=False):
    return _FakeWs(
        id=pk, pk=pk, organization=org, organization_id=org.pk, is_default=is_default
    )


def _make_user(
    *,
    global_orgs=(),
    member_orgs=(),
    workspaces=(),
    authenticated=True,
    user_id=None,
):
    global_ids = {o.pk for o in global_orgs}
    member_ids = {o.pk for o in member_orgs} | global_ids
    ws_ids = {w.pk for w in workspaces}
    user = SimpleNamespace(
        id=user_id or uuid.uuid4(),
        is_authenticated=authenticated,
        organization=None,
    )
    user.has_global_workspace_access = MagicMock(
        side_effect=lambda org: getattr(org, "pk", None) in global_ids
    )
    user.can_access_organization = MagicMock(
        side_effect=lambda org: getattr(org, "pk", None) in member_ids
    )
    user.can_access_workspace = MagicMock(
        side_effect=lambda ws: getattr(ws, "pk", None) in ws_ids
    )
    return user


def test_explicit_member_no_workspace_denied_even_with_admin_ambient_context():
    org_a = _make_org(uuid.uuid4())
    ws_1 = _make_ws(uuid.uuid4(), org_a, is_default=True)
    admin = _make_user(global_orgs=[org_a], workspaces=[ws_1])
    member = _make_user(member_orgs=[org_a])

    clear_workspace_context()
    set_workspace_context(workspace=ws_1, organization=org_a, user=admin)
    try:
        req = SimpleNamespace(user=member, organization=org_a, workspace=None)
        assert request_workspace_filter(req) == Q(pk__in=[])
        assert request_workspace_or_org_filter(req) == Q(pk__in=[])
    finally:
        clear_workspace_context()


def test_explicit_missing_org_not_recovered_from_context_or_user():
    org_a = _make_org(uuid.uuid4())
    ws_1 = _make_ws(uuid.uuid4(), org_a, is_default=True)
    admin = _make_user(global_orgs=[org_a], workspaces=[ws_1])
    admin.organization = org_a

    clear_workspace_context()
    set_workspace_context(workspace=ws_1, organization=org_a, user=admin)
    try:
        req = SimpleNamespace(user=admin, organization=None, workspace=None)
        assert request_workspace_filter(req) == Q(pk__in=[])
    finally:
        clear_workspace_context()


def test_explicit_admin_no_workspace_scopes_to_explicit_org_and_prefix():
    org_a = _make_org(uuid.uuid4())
    admin = _make_user(global_orgs=[org_a])
    req = SimpleNamespace(user=admin, organization=org_a, workspace=None)

    assert request_workspace_filter(req) == Q(organization=org_a)
    assert request_workspace_filter(req, field_name="dataset__workspace") == Q(
        dataset__organization=org_a
    )


def test_context_assembled_caller_rechecks_org_and_workspace_grants():
    org_a = _make_org(uuid.uuid4())
    ws_2 = _make_ws(uuid.uuid4(), org_a, is_default=False)
    revoked_ws_user = _make_user(member_orgs=[org_a], workspaces=[])
    valid_ws_user = _make_user(member_orgs=[org_a], workspaces=[ws_2])

    clear_workspace_context()
    try:
        set_workspace_context(workspace=ws_2, organization=org_a, user=revoked_ws_user)
        _, _, _, allowed_revoked = _resolve_scope(None)
        assert allowed_revoked is False
        assert request_workspace_filter(None) == Q(pk__in=[])

        set_workspace_context(workspace=ws_2, organization=org_a, user=valid_ws_user)
        _, _, _, allowed_valid = _resolve_scope(None)
        assert allowed_valid is True
        assert request_workspace_filter(None) == workspace_filter(ws_2)
    finally:
        clear_workspace_context()


def test_optimizer_decides_no_workspace_role_once_and_zero_with_workspace():
    org_a = _make_org(uuid.uuid4())
    ws_2 = _make_ws(uuid.uuid4(), org_a, is_default=False)
    admin = _make_user(global_orgs=[org_a], workspaces=[ws_2])

    fake_qs = MagicMock()
    fake_qs.select_related.return_value.prefetch_related.return_value.filter.return_value.distinct.return_value = fake_qs

    with patch("model_hub.utils.workspace_scope.OptimizeDataset") as mock_model:
        mock_model.no_workspace_objects = fake_qs
        req_no_ws = SimpleNamespace(user=admin, organization=org_a, workspace=None)
        scoped_optimize_dataset_queryset(req_no_ws)
        assert admin.has_global_workspace_access.call_count == 1

        admin.has_global_workspace_access.reset_mock()
        req_ws = SimpleNamespace(user=admin, organization=org_a, workspace=ws_2)
        scoped_optimize_dataset_queryset(req_ws)
        assert admin.has_global_workspace_access.call_count == 0


def test_prompt_metrics_service_rejects_org_mismatch_before_template_query():
    org_a = _make_org(uuid.uuid4())
    org_b = _make_org(uuid.uuid4())
    admin_a = _make_user(global_orgs=[org_a])

    clear_workspace_context()
    set_workspace_context(workspace=None, organization=org_a, user=admin_a)
    try:
        with patch("model_hub.services.prompt_metrics.PromptTemplate") as mock_pt:
            with pytest.raises(Http404):
                _get_prompt_template_for_metrics(str(uuid.uuid4()), str(org_b.id))
            mock_pt.no_workspace_objects.filter.assert_not_called()
    finally:
        clear_workspace_context()


def test_ai_tools_owner_scope_kb_and_source_visibility_fail_closed():
    org_a = _make_org(uuid.uuid4())
    member = _make_user(member_orgs=[org_a])
    member_ctx = ToolContext(user=member, organization=org_a, workspace=None)
    missing_org_ctx = ToolContext(user=member, organization=None, workspace=None)

    assert _owner_scope(member_ctx, prefix="project__") == (
        Q(project__organization=org_a) & Q(pk__in=[])
    )
    assert kb_visible_to_context(str(uuid.uuid4()), missing_org_ctx) is False

    with patch(
        "ee.agenthub.eval_orchestrator.utils.ch_source_exists"
    ) as mock_ch_exists:
        assert _source_is_visible("trace", str(uuid.uuid4()), member_ctx) is False
        mock_ch_exists.assert_not_called()


def test_evaluator_bound_kb_tool_enforces_allowlist_and_revalidates_workspace_grant():
    org_a = _make_org(uuid.uuid4())
    ws_2 = _make_ws(uuid.uuid4(), org_a, is_default=False)
    kb_allowed = str(uuid.uuid4())
    kb_other = str(uuid.uuid4())

    evaluator_no_binding = AgentEvaluator(
        rule_prompt="Check KB",
        output_type="Pass/Fail",
        organization_id=str(org_a.id),
        knowledge_base_id=kb_allowed,
    )
    tool_none, ids_none = evaluator_no_binding._build_bound_kb_tool([kb_allowed])
    assert tool_none is None
    assert ids_none == []

    user = _make_user(member_orgs=[org_a], workspaces=[ws_2])
    binding = {
        "actor_id": str(user.id),
        "organization_id": str(org_a.id),
        "workspace_id": str(ws_2.id),
        "approved_kb_ids": [kb_allowed],
    }
    evaluator = AgentEvaluator(
        rule_prompt="Check KB",
        output_type="Pass/Fail",
        organization_id=str(org_a.id),
        workspace_id=str(ws_2.id),
        user_id=str(user.id),
        knowledge_base_id=kb_allowed,
        kb_binding=binding,
    )
    bound_ctx = ToolContext(user=user, organization=org_a, workspace=ws_2)
    base_tool = MagicMock()
    base_tool.description = "Search KB"
    base_tool.category = "web"
    base_tool.execute.return_value = ToolResult(content="matched chunk")

    with (
        patch.object(evaluator, "_resolve_bound_kb_context", return_value=bound_ctx),
        patch("ai_tools.tools.web.kb_search.kb_visible_to_context", return_value=True),
        patch("ai_tools.registry.registry.get", return_value=base_tool),
    ):
        bound_tool, visible_ids = evaluator._build_bound_kb_tool([kb_allowed, kb_other])
        assert bound_tool is not None
        assert visible_ids == [kb_allowed]

        # Unapproved KB ID is refused without invoking base_tool.execute.
        denied_other = bound_tool.execute(
            KBSearchInput(query="q", kb_id=kb_other), bound_ctx
        )
        assert denied_other.is_error is True
        base_tool.execute.assert_not_called()

        # Approved KB ID runs when binding is still valid.
        ok = bound_tool.execute(KBSearchInput(query="q", kb_id=kb_allowed), bound_ctx)
        assert ok.is_error is False
        assert ok.content == "matched chunk"
        base_tool.execute.assert_called_once()

    # Revoking workspace access at execution blocks retrieval.
    base_tool.execute.reset_mock()
    with patch.object(evaluator, "_resolve_bound_kb_context", return_value=None):
        revoked_res = bound_tool.execute(
            KBSearchInput(query="q", kb_id=kb_allowed), bound_ctx
        )
        assert revoked_res.is_error is True
        base_tool.execute.assert_not_called()
