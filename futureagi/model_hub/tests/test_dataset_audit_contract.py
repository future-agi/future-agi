"""Real mutations and shared wire examples for the generated frontend guard."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from django.utils.dateparse import parse_datetime

from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.tests.test_dataset_audit import query, read, tenants  # noqa: F401

FIXTURES = (
    Path(__file__).resolve().parents[3]
    / "frontend/src/api/contracts/__tests__/fixtures/dataset-audit.json"
)


def test_real_workspace_role_mutation_keeps_exact_old_and_new_levels(tenants):
    a, b, clients = tenants
    read(clients["a"], query(a, "workspace"))
    membership = OrganizationMembership.no_workspace_objects.create(
        user=b["user"],
        organization=a["org"],
        level=3,
        role="Member",
        is_active=True,
    )
    workspace_member = WorkspaceMembership.no_workspace_objects.create(
        user=b["user"],
        workspace=a["workspace"],
        level=1,
        role="workspace_viewer",
        organization_membership=membership,
        is_active=True,
    )
    url = f"/accounts/workspace/{a['workspace'].pk}/members/role/"
    # As in accounts/tests/conftest.py, isolate the entitlement gate only.
    # The view, authorization, ORM mutation and audit writer are all real.
    with patch("tfc.ee_gating.check_ee_feature", return_value=None):
        response = clients["a"].post(
            url, {"user_id": str(b["user"].pk), "ws_level": 3}, format="json"
        )
    assert response.status_code == 200, response.content
    assert response.json()["result"]["ws_level"] == 3
    workspace_member.refresh_from_db()
    assert workspace_member.level == 3
    assert workspace_member.role == "workspace_member"
    logged = AuditLog.objects.get(
        organization=a["org"],
        action="workspace_member.role_updated",
        target_id=b["user"].pk,
    )
    assert logged.changes == {
        "workspace_id": str(a["workspace"].pk),
        "ws_level": {"old": 1, "new": 3},
    }
    params = query(a, "workspace", action="workspace_member.role_updated")
    body = read(clients["a"], params)
    assert body["total"] == 1
    entry = body["entries"][0]
    assert entry["id"] == f"log:{logged.pk}"
    assert entry["target"] == {"kind": "user", "id": str(b["user"].pk), "label": None}
    assert entry["changes"] == {"before": {"level": 1}, "after": {"level": 3}}
    assert entry["diff"] == [{"field": "level", "before": "1", "after": "3"}]
    assert entry["scope"] == body["scope"]
    assert read(clients["a"], params)["entries"] == [entry]
    assert read(clients["b"], query(b, "workspace"))["entries"] == []
    workspace_member.delete()
    assert read(clients["a"], params)["entries"] == [entry]


@pytest.mark.parametrize(
    "changes,expected",
    [
        (
            {"ws_level": {"old": 1, "new": 8}},
            {"before": {"level": 1}, "after": {"level": 8}},
        ),
        (
            {"role": "Viewer", "level": 1, "is_active": False},
            {"before": {"role": "Viewer", "level": 1, "is_active": False}},
        ),
        (
            {"before": {"level": 1}, "after": {"level": 3}},
            {"before": {"level": 1}, "after": {"level": 3}},
        ),
        (
            {"ws_level": {"old": {"private": "hidden"}, "new": True}},
            {"before": {}, "after": {}},
        ),
        (
            {
                "before": {"role": {"private": "hidden"}, "is_active": "hidden"},
                "after": {"level": 3, "private": "hidden"},
            },
            {"before": {}, "after": {"level": 3}},
        ),
    ],
)
def test_membership_formats_allow_only_safe_typed_values(tenants, changes, expected):
    a, _, clients = tenants
    read(clients["a"], query(a, "workspace"))
    AuditLog.objects.create(
        organization=a["org"],
        actor=a["user"],
        scope="workspace",
        action="workspace_member.role_updated",
        target_id=a["user"].pk,
        changes=changes,
        metadata={"workspace_id": str(a["workspace"].pk)},
    )
    body = read(clients["a"], query(a, "workspace"))
    assert body["total"] == 1
    assert body["entries"][0]["changes"] == expected
    assert "hidden" not in str(body)


def _substitute(value, replacements):
    if isinstance(value, str):
        return replacements.get(value, value)
    if isinstance(value, dict):
        return {key: _substitute(item, replacements) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, replacements) for item in value]
    return value


def test_real_audit_responses_match_frontend_guard_wire_examples(tenants):
    a, _, clients = tenants
    examples = json.loads(FIXTURES.read_text())
    saved_example = examples["saved"]["data"]
    sample_entry = saved_example["entries"][0]
    replacements = {
        saved_example["scope"]["id"]: str(a["dataset"].pk),
        saved_example["scope"]["name"]: a["dataset"].name,
        sample_entry["actor"]["id"]: str(a["user"].pk),
        sample_entry["actor"]["name"]: a["user"].name,
    }
    assert read(clients["a"], query(a)) == _substitute(
        examples["empty"]["data"], replacements
    )
    saved = clients["a"].post(
        f"/model-hub/datasets/{a['dataset'].pk}/versions/",
        {"items": [], "description": "Ready for review"},
        format="json",
    )
    assert saved.status_code == 201, saved.content
    version_id = saved.json()["result"]["id"]
    logged = AuditLog.objects.get(action="dataset.version_saved", target_id=version_id)
    AuditLog.objects.filter(pk=logged.pk).update(
        created_at=parse_datetime(sample_entry["at"])
    )
    replacements.update(
        {
            sample_entry["id"]: f"log:{logged.pk}",
            sample_entry["target"]["id"]: version_id,
        }
    )
    assert read(clients["a"], query(a)) == _substitute(saved_example, replacements)
    invalid = clients["a"].get("/model-hub/audit/")
    assert invalid.status_code == examples["invalid_scope"]["status"] == 400
    assert invalid.json() == examples["invalid_scope"]["data"]


def test_audit_declares_both_runtime_validators_and_error_schemas(tenants):
    a, _, clients = tenants
    read(clients["a"], query(a))
    from model_hub.serializers.contracts import ModelHubErrorResponseSerializer
    from model_hub.serializers.dataset_audit import DatasetAuditResponseSerializer
    from model_hub.views.dataset_audit import DatasetAuditView

    operation = DatasetAuditView.get._swagger_auto_schema
    assert operation["runtime_request_validation"] is True
    assert operation["runtime_response_validation"] is True
    assert operation["responses"] == {
        200: DatasetAuditResponseSerializer,
        **dict.fromkeys((400, 403, 404, 409, 500), ModelHubErrorResponseSerializer),
    }
