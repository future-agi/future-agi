"""Regression tests for agent eval identity, chat sim usage metrics, workspace fallback access, idempotent eval charging, and truncated prompt_config rejection."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from accounts.services.organization_access import (
    is_organization_admin,
    membership_level,
)
from model_hub.views.prompt_template import _contains_truncation_marker


def test_organization_access_helpers_fail_closed_for_none_actor():
    """Missing actor must never raise AttributeError or grant admin privileges."""
    org = SimpleNamespace(id="org-1")
    assert membership_level(None, org) == 0
    assert is_organization_admin(None, org) is False
    assert is_organization_admin(SimpleNamespace(), None) is False


def test_agent_evaluator_build_tool_context_never_borrows_unrelated_org_user(
    monkeypatch,
):
    """AgentEvaluator._build_tool_context must leave user=None when user_id is unset or invalid."""
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    org = SimpleNamespace(id="org-1")
    unrelated_owner = SimpleNamespace(id="owner-1", is_active=True)

    monkeypatch.setattr(
        "accounts.models.organization.Organization.objects.get",
        lambda **kw: org,
    )
    user_filter_calls = []

    def _fake_user_filter(**kw):
        user_filter_calls.append(kw)
        if kw.get("id") == "member-1":
            return SimpleNamespace(
                first=lambda: SimpleNamespace(
                    id="member-1",
                    is_active=True,
                    can_access_organization=lambda o: o is org,
                )
            )
        if kw.get("id") == "revoked-1":
            return SimpleNamespace(
                first=lambda: SimpleNamespace(
                    id="revoked-1",
                    is_active=True,
                    can_access_organization=lambda o: False,
                )
            )
        return SimpleNamespace(first=lambda: unrelated_owner)

    monkeypatch.setattr("accounts.models.user.User.objects.filter", _fake_user_filter)

    # Unset user_id: never falls back to unrelated_owner.
    ev_no_user = AgentEvaluator.__new__(AgentEvaluator)
    ev_no_user.organization_id = "org-1"
    ev_no_user.workspace_id = None
    ev_no_user.user_id = None
    ctx_none = ev_no_user._build_tool_context()
    assert ctx_none.user is None
    assert ctx_none.organization is org

    # Revoked member: rejected and user stays None.
    ev_revoked = AgentEvaluator.__new__(AgentEvaluator)
    ev_revoked.organization_id = "org-1"
    ev_revoked.workspace_id = None
    ev_revoked.user_id = "revoked-1"
    ctx_revoked = ev_revoked._build_tool_context()
    assert ctx_revoked.user is None

    # Active org member: attributed to that exact user.
    ev_member = AgentEvaluator.__new__(AgentEvaluator)
    ev_member.organization_id = "org-1"
    ev_member.workspace_id = None
    ev_member.user_id = "member-1"
    ctx_member = ev_member._build_tool_context()
    assert ctx_member.user is not None
    assert ctx_member.user.id == "member-1"


def test_contains_truncation_marker_detects_nested_mcp_preview():
    """Truncated MCP prompt_config payloads must be detected recursively."""
    truncated_config = [
        {
            "messages": [
                {
                    "role": "system",
                    "content": [
                        {"type": "text", "text": ("A" * 2000) + "\u2026 [truncated]"}
                    ],
                }
            ]
        }
    ]
    complete_config = [
        {
            "messages": [
                {"role": "system", "content": [{"type": "text", "text": "A" * 5000}]}
            ]
        }
    ]
    assert _contains_truncation_marker(truncated_config) is True
    assert _contains_truncation_marker(complete_config) is False


def test_claim_standalone_eval_charge_is_idempotent_across_retries(monkeypatch):
    """_claim_standalone_eval_charge returns True once and False on retry."""
    from sdk.utils.evaluations import _claim_standalone_eval_charge

    stored_row = SimpleNamespace(id="eval-1", metadata={}, saved=0)

    def _save(update_fields=None):
        stored_row.saved += 1

    stored_row.save = _save

    class _DummyAtomic:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("django.db.transaction.atomic", lambda: _DummyAtomic())
    fake_qs = MagicMock()
    fake_qs.filter.return_value.first.return_value = stored_row
    monkeypatch.setattr(
        "model_hub.models.evaluation.Evaluation.no_workspace_objects.select_for_update",
        lambda: fake_qs,
    )

    assert _claim_standalone_eval_charge("eval-1") is True
    assert stored_row.metadata["_charged"] is True
    assert stored_row.saved == 1

    # Retry after charge: returns False and does not charge again.
    assert _claim_standalone_eval_charge("eval-1") is False
    assert stored_row.saved == 1
