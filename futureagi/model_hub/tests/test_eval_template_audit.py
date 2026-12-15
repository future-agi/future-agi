"""User eval template creates, updates and deletes leave an audit row (TH-11126).

Before this, a code template could be created, changed or deleted with no
record of who did it: the template row has no actor column, drafts get no
version row, and updates and deletes wrote nothing. Each row must name the
actor, the organization and the template, and carry a content hash before
and after, never the code, prompt or name itself.
"""

from __future__ import annotations

import pytest

from accounts.models.audit_log import AuditLog, AuditScope
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.services.eval_template_audit import content_sha256

pytestmark = pytest.mark.django_db

_CREATE_V2_URL = "/model-hub/eval-templates/create-v2/"
_LEGACY_UPDATE_URL = "/model-hub/update-eval-template/"
_DELETE_URL = "/model-hub/delete-eval-template/"
_BULK_DELETE_URL = "/model-hub/eval-templates/bulk-delete/"
_CODE = "def evaluate(row):\n    return 1.0"
_SECRET_NAME = "audit-code-eval"


def _update_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/update/"


def _code_payload(**overrides):
    payload = {
        "name": _SECRET_NAME,
        "eval_type": "code",
        "instructions": "",
        "code": _CODE,
        "code_language": "python",
        "model": "turing_large",
        "output_type": "pass_fail",
        "is_draft": False,
    }
    payload.update(overrides)
    return payload


def _create(auth_client, payload):
    response = auth_client.post(_CREATE_V2_URL, payload, format="json")
    assert response.status_code == 200, response.data
    return response.data["result"]["id"]


def _rows(template_id, action):
    return list(
        AuditLog.objects.filter(target_id=template_id, action=action).order_by(
            "created_at"
        )
    )


def _assert_no_content(row):
    flat = repr(row.changes) + repr(row.metadata)
    assert _CODE not in flat
    assert "def evaluate" not in flat
    assert _SECRET_NAME not in flat


def test_create_v2_writes_created_row_with_actor_org_and_hash(
    auth_client, user, organization
):
    template_id = _create(auth_client, _code_payload())

    rows = _rows(template_id, "eval_template.created")
    assert len(rows) == 1
    row = rows[0]
    template = EvalTemplate.objects.get(id=template_id)
    assert row.actor_id == user.id
    assert row.organization_id == organization.id
    assert row.metadata["route"] == "create-v2"
    assert row.metadata["eval_type"] == "code"
    assert row.metadata["eval_type_id"] == "CustomCodeEval"
    assert row.metadata["api_key_id"] is None
    assert row.metadata["content_sha256"] == content_sha256(template)
    expected_scope = (
        AuditScope.WORKSPACE if template.workspace_id else AuditScope.ORGANIZATION
    )
    assert row.scope == expected_scope
    _assert_no_content(row)


def test_create_v2_draft_also_writes_created_row(auth_client, user):
    template_id = _create(
        auth_client,
        {
            "name": "draft-audit-eval",
            "eval_type": "llm",
            "instructions": "Draft {{response}}",
            "model": "turing_large",
            "output_type": "pass_fail",
            "is_draft": True,
        },
    )

    rows = _rows(template_id, "eval_template.created")
    assert len(rows) == 1
    assert rows[0].actor_id == user.id
    assert rows[0].metadata["visible_ui"] is False


def test_update_v2_records_changed_fields_and_hash_before_and_after(auth_client, user):
    template_id = _create(auth_client, _code_payload())
    before = content_sha256(EvalTemplate.objects.get(id=template_id))

    response = auth_client.put(
        _update_url(template_id),
        {"code": "def evaluate(row):\n    return 0.0"},
        format="json",
    )
    assert response.status_code == 200, response.data

    rows = _rows(template_id, "eval_template.updated")
    assert len(rows) == 1
    row = rows[0]
    after = content_sha256(EvalTemplate.objects.get(id=template_id))
    assert before != after
    assert row.actor_id == user.id
    assert row.metadata["route"] == "update-v2"
    assert row.changes["content_sha256"] == {"old": before, "new": after}
    assert "criteria" in row.changes["changed_fields"]
    assert "updated_at" not in row.changes["changed_fields"]
    assert "return 0.0" not in repr(row.changes) + repr(row.metadata)
    _assert_no_content(row)


def test_update_v2_metadata_only_change_keeps_hash(auth_client):
    template_id = _create(auth_client, _code_payload())
    before = content_sha256(EvalTemplate.objects.get(id=template_id))

    response = auth_client.put(
        _update_url(template_id),
        {"description": "renamed description"},
        format="json",
    )
    assert response.status_code == 200, response.data

    rows = _rows(template_id, "eval_template.updated")
    assert len(rows) == 1
    assert rows[0].changes["content_sha256"] == {"old": before, "new": before}
    assert rows[0].changes["changed_fields"] == ["description"]
    assert "renamed description" not in repr(rows[0].changes)


def test_legacy_update_writes_updated_row(auth_client, user):
    template_id = _create(auth_client, _code_payload())

    response = auth_client.post(
        _LEGACY_UPDATE_URL,
        {"eval_template_id": template_id, "description": "legacy edit"},
        format="json",
    )
    assert response.status_code == 200, response.data

    rows = _rows(template_id, "eval_template.updated")
    assert len(rows) == 1
    assert rows[0].actor_id == user.id
    assert rows[0].metadata["route"] == "legacy-update"
    assert rows[0].changes["changed_fields"] == ["description"]
    _assert_no_content(rows[0])


def test_delete_writes_deleted_row(auth_client, user, organization):
    template_id = _create(auth_client, _code_payload())

    response = auth_client.post(
        _DELETE_URL, {"eval_template_id": template_id}, format="json"
    )
    assert response.status_code == 200, response.data

    rows = _rows(template_id, "eval_template.deleted")
    assert len(rows) == 1
    assert rows[0].actor_id == user.id
    assert rows[0].organization_id == organization.id
    assert rows[0].metadata["route"] == "delete"
    _assert_no_content(rows[0])


def test_bulk_delete_writes_one_row_per_deleted_template(auth_client, user):
    first = _create(auth_client, _code_payload(name="bulk-audit-one"))
    second = _create(auth_client, _code_payload(name="bulk-audit-two"))

    response = auth_client.post(
        _BULK_DELETE_URL, {"template_ids": [first, second]}, format="json"
    )
    assert response.status_code == 200, response.data
    assert response.json()["result"]["deleted_count"] == 2

    for template_id in (first, second):
        rows = _rows(template_id, "eval_template.deleted")
        assert len(rows) == 1
        assert rows[0].actor_id == user.id
        assert rows[0].metadata["route"] == "bulk-delete"


def test_no_row_for_a_refused_change_to_a_system_template(auth_client):
    system_template = EvalTemplate.no_workspace_objects.create(
        name="system-audit-eval",
        organization=None,
        owner=OwnerChoices.SYSTEM.value,
        config={"eval_type_id": "CustomPromptEvaluator"},
    )

    response = auth_client.post(
        _DELETE_URL, {"eval_template_id": str(system_template.id)}, format="json"
    )
    assert response.status_code == 404

    assert not AuditLog.objects.filter(target_id=system_template.id).exists()
