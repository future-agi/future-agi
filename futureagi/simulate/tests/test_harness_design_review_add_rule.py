"""Unit tests for adding a new rule in environment design review."""

from __future__ import annotations

import contextlib
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.services import harness_design_contract as contract_svc
from simulate.services import harness_design_review as review_svc
from simulate.services.hosted_harness import HostedHarnessError


def _sample_proposal() -> dict:
    return {
        "tables": [{"id": "tb1", "name": "orders", "columns": ["order_id"]}],
        "tools": [{"id": "t1", "name": "lookup_order", "source": "agent_prompt"}],
        "rules": [
            {
                "id": "rule-1",
                "text": "Greet the caller.",
                "source": "agent_prompt",
            }
        ],
        "use_cases": [
            {
                "id": "use-case-1",
                "text": "Check an order.",
                "planned_scenarios": 3,
            }
        ],
        "scenario_count": 3,
    }


def _make_job(edits: list[dict] | None = None):
    job = SimpleNamespace(
        id=uuid.uuid4(),
        payload={
            "metadata": {
                review_svc.REVIEW_KEY: {
                    "status": review_svc.AWAITING_APPROVAL,
                    "proposal": _sample_proposal(),
                    "edits": list(edits or []),
                }
            }
        },
        save=MagicMock(),
    )
    return job


def _add_edit(job, *, op, kind, item_id="", text=None):
    user = SimpleNamespace(pk=42)
    qs = MagicMock()
    qs.select_for_update.return_value.get.return_value = job
    with (
        patch.object(
            review_svc.transaction, "atomic", side_effect=contextlib.nullcontext
        ),
        patch.object(review_svc.HostedHarnessJob, "no_workspace_objects", qs),
    ):
        return review_svc.add_edit(
            job,
            op=op,
            kind=kind,
            item_id=item_id,
            text=text,
            user=user,
        )


def test_add_rule_appends_rule_marked_from_your_change():
    job = _make_job()
    _add_edit(
        job,
        op="add",
        kind="rule",
        item_id="",
        text="  Always verify account ownership before refunding.  ",
    )

    review = job.payload["metadata"][review_svc.REVIEW_KEY]
    assert len(review["edits"]) == 1
    edit = review["edits"][0]
    assert edit["op"] == "add"
    assert edit["kind"] == "rule"
    assert edit["id"].startswith("rule-added-")
    assert edit["text"] == "Always verify account ownership before refunding."

    effective = review_svc._effective(review["proposal"], review["edits"])
    assert len(effective["rules"]) == 2
    added = effective["rules"][1]
    assert added["id"] == edit["id"]
    assert added["text"] == "Always verify account ownership before refunding."
    assert added["source"] == "your_change"
    assert added["edited"] is True
    assert added["removed"] is False


def test_added_rule_can_be_reworded_and_removed():
    job = _make_job()
    _add_edit(job, op="add", kind="rule", text="Verify caller identity first.")
    review = job.payload["metadata"][review_svc.REVIEW_KEY]
    added_id = review["edits"][0]["id"]

    _add_edit(
        job,
        op="edit",
        kind="rule",
        item_id=added_id,
        text="Verify caller identity and ZIP code first.",
    )
    review = job.payload["metadata"][review_svc.REVIEW_KEY]
    effective = review_svc._effective(review["proposal"], review["edits"])
    added = next(r for r in effective["rules"] if r["id"] == added_id)
    assert added["text"] == "Verify caller identity and ZIP code first."
    assert added["source"] == "your_change"
    assert added["edited"] is True

    _add_edit(job, op="remove", kind="rule", item_id=added_id)
    review = job.payload["metadata"][review_svc.REVIEW_KEY]
    effective = review_svc._effective(review["proposal"], review["edits"])
    added = next(r for r in effective["rules"] if r["id"] == added_id)
    assert added["removed"] is True


def test_add_op_rejects_non_rule_kinds_empty_text_and_overlong_text():
    job = _make_job()
    with pytest.raises(HostedHarnessError) as exc_kind:
        _add_edit(job, op="add", kind="tool", text="New tool")
    assert exc_kind.value.code == "design_edit_invalid"
    assert exc_kind.value.status_code == 422

    with pytest.raises(HostedHarnessError) as exc_empty:
        _add_edit(job, op="add", kind="rule", text="   ")
    assert exc_empty.value.code == "design_edit_invalid"
    assert exc_empty.value.status_code == 422

    with pytest.raises(HostedHarnessError) as exc_long:
        _add_edit(
            job,
            op="add",
            kind="rule",
            text="x" * (review_svc.MAX_RULE_CHARS + 1),
        )
    assert exc_long.value.code == "design_edit_invalid"
    assert exc_long.value.status_code == 422


def test_apply_edits_to_contract_includes_added_rules_and_respects_edits_and_removals():
    contract = {
        "hard_constraints": ["Greet the caller."],
        "real_use_cases": ["Check an order."],
    }
    edits = [
        {"op": "add", "kind": "rule", "id": "rule-added-1", "text": "Never share PII."},
        {
            "op": "add",
            "kind": "rule",
            "id": "rule-added-2",
            "text": "Temporary rule.",
        },
        {
            "op": "edit",
            "kind": "rule",
            "id": "rule-added-1",
            "text": "Never share customer PII.",
        },
        {"op": "remove", "kind": "rule", "id": "rule-added-2"},
    ]

    updated = contract_svc.apply_edits_to_contract(contract, edits)

    assert updated["hard_constraints"] == [
        "Greet the caller.",
        "Never share customer PII.",
    ]
    assert any(
        "rule added - Never share customer PII." in line
        for line in updated.get("amendments", [])
    )
    assert not any("Temporary rule." in line for line in updated.get("amendments", []))


def test_design_edit_request_serializer_allows_add_rule_and_rejects_invalid():
    from simulate.serializers.harness_design_review import DesignEditRequestSerializer

    ok = DesignEditRequestSerializer(
        data={"op": "add", "kind": "rule", "text": "Escalate billing disputes."}
    )
    assert ok.is_valid(), ok.errors

    bad_kind = DesignEditRequestSerializer(
        data={"op": "add", "kind": "tool", "text": "Escalate billing disputes."}
    )
    assert not bad_kind.is_valid()
    assert "kind" in bad_kind.errors

    bad_empty = DesignEditRequestSerializer(
        data={"op": "add", "kind": "rule", "text": "   "}
    )
    assert not bad_empty.is_valid()
    assert "text" in bad_empty.errors

    bad_edit_no_id = DesignEditRequestSerializer(
        data={"op": "edit", "kind": "rule", "text": "Updated rule."}
    )
    assert not bad_edit_no_id.is_valid()
    assert "id" in bad_edit_no_id.errors


def test_add_rule_ignores_caller_supplied_id_and_avoids_collision():
    job = _make_job()
    _add_edit(
        job,
        op="add",
        kind="rule",
        item_id="rule-1",
        text="Confirm shipping address before reshipping.",
    )

    review = job.payload["metadata"][review_svc.REVIEW_KEY]
    edit = review["edits"][0]
    assert edit["id"] != "rule-1"
    assert edit["id"].startswith("rule-added-")

    effective = review_svc._effective(review["proposal"], review["edits"])
    assert [r["text"] for r in effective["rules"]] == [
        "Greet the caller.",
        "Confirm shipping address before reshipping.",
    ]

    contract = {
        "hard_constraints": ["Greet the caller."],
        "real_use_cases": ["Check an order."],
    }
    updated = contract_svc.apply_edits_to_contract(contract, review["edits"])
    assert updated["hard_constraints"] == [
        "Greet the caller.",
        "Confirm shipping address before reshipping.",
    ]
