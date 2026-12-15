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


# Routes that create, copy, switch or delete a template outside the five
# above: the legacy creates, duplicate, the version routes, delete from a
# dataset and every "save as template" copy.

_CUSTOM_EVALS_URL = "/model-hub/create_custom_evals/"
_LEGACY_CREATE_URL = "/model-hub/eval-template/create/"
_DUPLICATE_URL = "/model-hub/duplicate-eval-template/"


def _versions_url(template_id, suffix):
    return f"/model-hub/eval-templates/{template_id}/versions/{suffix}"


def _only_row(template_id, action):
    rows = _rows(template_id, action)
    assert len(rows) == 1, rows
    return rows[0]


def _dataset(organization, workspace, user=None):
    from model_hub.models.develop_dataset import Dataset

    return Dataset.objects.create(
        name="audit-dataset",
        organization=organization,
        workspace=workspace,
        user=user,
    )


def _column(dataset, name):
    from model_hub.models.choices import DataTypeChoices, SourceChoices
    from model_hub.models.develop_dataset import Column

    column = Column.objects.create(
        name=name,
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [*(dataset.column_order or []), str(column.id)]
    dataset.save()
    return column


def _source_template(organization, workspace, name="audit-source-template"):
    return EvalTemplate.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        criteria="Evaluate the following: {{output}}",
        model="gpt-4",
        config={"required_keys": ["output"], "code": _CODE},
    )


def test_create_custom_evals_function_without_template_id_writes_created_row(
    auth_client, user, organization
):
    response = auth_client.post(
        _CUSTOM_EVALS_URL,
        {
            "name": _SECRET_NAME,
            "template_type": "Function",
            "output_type": "Pass/Fail",
            "required_keys": ["text"],
            "criteria": "Check {{text}}",
            "config": {"config": {"code": _CODE}},
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    template_id = response.data["result"]["eval_template_id"]

    row = _only_row(template_id, "eval_template.created")
    template = EvalTemplate.objects.get(id=template_id)
    # The caller's config is stored as sent, code included.
    assert template.config["config"]["code"] == _CODE
    assert row.actor_id == user.id
    assert row.organization_id == organization.id
    assert row.metadata["route"] == "create-custom-evals"
    assert row.metadata["content_sha256"] == content_sha256(template)
    _assert_no_content(row)


def test_legacy_eval_template_create_writes_created_row(
    auth_client, user, organization
):
    response = auth_client.post(
        _LEGACY_CREATE_URL,
        {
            "name": _SECRET_NAME,
            "owner": OwnerChoices.USER.value,
            "config": {
                "eval_type_id": "CustomCodeEval",
                "code": _CODE,
                "required_keys": ["response"],
            },
            "eval_tags": ["code"],
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    template = EvalTemplate.objects.get(name=_SECRET_NAME, organization=organization)

    row = _only_row(template.id, "eval_template.created")
    assert row.actor_id == user.id
    assert row.organization_id == organization.id
    assert row.metadata["route"] == "legacy-create"
    assert row.metadata["content_sha256"] == content_sha256(template)
    _assert_no_content(row)


def test_duplicate_writes_created_row_for_the_copy(auth_client, user):
    source_id = _create(auth_client, _code_payload())

    response = auth_client.post(
        _DUPLICATE_URL,
        {"eval_template_id": source_id, "name": "audit-duplicate-copy"},
        format="json",
    )
    assert response.status_code == 200, response.data
    copy_id = response.data["result"]["eval_template_id"]

    row = _only_row(copy_id, "eval_template.created")
    source = EvalTemplate.objects.get(id=source_id)
    assert row.actor_id == user.id
    assert row.metadata["route"] == "duplicate"
    assert row.metadata["source_template_id"] == source_id
    assert row.metadata["content_sha256"] == content_sha256(source)
    assert "audit-duplicate-copy" not in repr(row.changes) + repr(row.metadata)
    _assert_no_content(row)
    # The source itself gets no row from the copy.
    assert len(_rows(source_id, "eval_template.created")) == 1


def test_version_create_writes_updated_row(auth_client, user):
    template_id = _create(auth_client, _code_payload())
    before = content_sha256(EvalTemplate.objects.get(id=template_id))

    response = auth_client.post(
        _versions_url(template_id, "create/"),
        {"criteria": "def evaluate(row):\n    return 0.5"},
        format="json",
    )
    assert response.status_code == 200, response.data

    row = _only_row(template_id, "eval_template.updated")
    after = content_sha256(EvalTemplate.objects.get(id=template_id))
    assert row.actor_id == user.id
    assert row.metadata["route"] == "version-create"
    assert row.metadata["version_id"] == response.data["result"]["id"]
    assert row.changes["content_sha256"] == {"old": before, "new": after}
    assert "criteria" in row.changes["changed_fields"]
    assert "return 0.5" not in repr(row.changes) + repr(row.metadata)
    _assert_no_content(row)


def _two_versions(auth_client):
    """A code template with V1 (the create) and V2 (a new default)."""
    from model_hub.models.evals_metric import EvalTemplateVersion

    template_id = _create(auth_client, _code_payload())
    v1 = EvalTemplateVersion.objects.get(eval_template_id=template_id, is_default=True)
    response = auth_client.post(
        _versions_url(template_id, "create/"),
        {"criteria": "def evaluate(row):\n    return 0.5"},
        format="json",
    )
    assert response.status_code == 200, response.data
    AuditLog.objects.filter(target_id=template_id).delete()
    return template_id, v1


def test_set_default_version_writes_updated_row(auth_client, user):
    template_id, v1 = _two_versions(auth_client)
    before = content_sha256(EvalTemplate.objects.get(id=template_id))

    response = auth_client.put(
        _versions_url(template_id, f"{v1.id}/set-default/"), {}, format="json"
    )
    assert response.status_code == 200, response.data

    row = _only_row(template_id, "eval_template.updated")
    after = content_sha256(EvalTemplate.objects.get(id=template_id))
    assert before != after
    assert row.actor_id == user.id
    assert row.metadata["route"] == "version-set-default"
    assert row.metadata["version_id"] == str(v1.id)
    assert row.changes["content_sha256"] == {"old": before, "new": after}
    _assert_no_content(row)


def test_restore_version_writes_updated_row(auth_client, user):
    template_id, v1 = _two_versions(auth_client)
    before = content_sha256(EvalTemplate.objects.get(id=template_id))

    response = auth_client.post(
        _versions_url(template_id, f"{v1.id}/restore/"), {}, format="json"
    )
    assert response.status_code == 200, response.data

    row = _only_row(template_id, "eval_template.updated")
    after = content_sha256(EvalTemplate.objects.get(id=template_id))
    assert before != after
    assert row.actor_id == user.id
    assert row.metadata["route"] == "version-restore"
    assert row.metadata["version_id"] == response.data["result"]["id"]
    assert row.metadata["restored_from_version_id"] == str(v1.id)
    assert row.changes["content_sha256"] == {"old": before, "new": after}
    _assert_no_content(row)


def test_delete_from_a_dataset_writes_deleted_row(
    auth_client, user, organization, workspace
):
    template_id = _create(auth_client, _code_payload())
    dataset = _dataset(organization, workspace, user)

    response = auth_client.delete(
        f"/model-hub/develops/{dataset.id}/delete_template_eval/{template_id}/"
    )
    assert response.status_code == 200, response.data

    row = _only_row(template_id, "eval_template.deleted")
    assert row.actor_id == user.id
    assert row.organization_id == organization.id
    assert row.metadata["route"] == "dataset-template-delete"
    assert row.metadata["dataset_id"] == str(dataset.id)
    _assert_no_content(row)


def _copy_row(source, organization, name, route):
    copy = EvalTemplate.no_workspace_objects.get(
        name=name, organization=organization, deleted=False
    )
    row = _only_row(copy.id, "eval_template.created")
    assert row.organization_id == organization.id
    assert row.metadata["route"] == route
    assert row.metadata["source_template_id"] == str(source.id)
    assert row.metadata["content_sha256"] == content_sha256(copy)
    assert name not in repr(row.changes) + repr(row.metadata)
    _assert_no_content(row)
    return row


def test_add_dataset_eval_save_as_template_writes_created_row(
    auth_client, user, organization, workspace
):
    dataset = _dataset(organization, workspace, user)
    _column(dataset, "Output Column")
    source = _source_template(organization, workspace)

    response = auth_client.post(
        f"/model-hub/develops/{dataset.id}/add_user_eval/",
        {
            "name": "audit-add-copy",
            "template_id": str(source.id),
            "config": {"mapping": {"output": "Output Column"}, "config": {}},
            "save_as_template": True,
            "run": False,
        },
        format="json",
    )
    assert response.status_code == 200, response.content

    row = _copy_row(
        source, organization, "audit-add-copy", "dataset-add-save-as-template"
    )
    assert row.actor_id == user.id
    assert row.metadata["dataset_id"] == str(dataset.id)


def test_edit_dataset_eval_save_as_template_writes_created_row(
    auth_client, user, organization, workspace
):
    from unittest.mock import patch

    from model_hub.models.evals_metric import UserEvalMetric

    dataset = _dataset(organization, workspace, user)
    output_column = _column(dataset, "Output Column")
    source = _source_template(organization, workspace)
    metric = UserEvalMetric.objects.create(
        name="audit-binding",
        template=source,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        config={},
    )

    with patch("model_hub.views.develop_dataset.run_evaluation_task.apply_async"):
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
            {
                "name": "audit-edit-copy",
                "save_as_template": True,
                "output_column_id": str(output_column.id),
                "config": {"mapping": {"output": str(output_column.id)}},
            },
            format="json",
        )
    assert response.status_code == 200, response.data

    row = _copy_row(
        source, organization, "audit-edit-copy", "dataset-edit-save-as-template"
    )
    assert row.actor_id == user.id
    assert row.metadata["dataset_id"] == str(dataset.id)


def test_compare_eval_save_as_template_writes_created_row(
    auth_client, user, organization, workspace
):
    base = _dataset(organization, workspace, user)
    compared = _dataset(organization, workspace, user)
    for dataset in (base, compared):
        _column(dataset, "input")
    source = _source_template(organization, workspace)
    source.config = {"required_keys": ["input"], "code": _CODE}
    source.save(update_fields=["config"])

    response = auth_client.post(
        f"/model-hub/datasets/{base.id}/compare-datasets/add-eval/",
        {
            "name": "audit-compare-copy",
            "template_id": str(source.id),
            "config": {"mapping": {"input": "input"}},
            "dataset_ids": [str(compared.id)],
            "save_as_template": True,
        },
        format="json",
    )
    assert response.status_code == 200, response.content

    row = _copy_row(
        source, organization, "audit-compare-copy", "compare-save-as-template"
    )
    assert row.actor_id == user.id
    assert row.metadata["dataset_id"] == str(base.id)


def test_experiment_eval_save_as_template_writes_created_row(
    auth_client, user, organization, workspace
):
    from unittest.mock import patch

    from model_hub.models.choices import StatusType
    from model_hub.models.experiments import ExperimentsTable

    dataset = _dataset(organization, workspace, user)
    output_column = _column(dataset, "Output Column")
    experiment = ExperimentsTable.objects.create(
        name="audit-experiment",
        dataset=dataset,
        column=output_column,
        status=StatusType.COMPLETED.value,
    )
    source = _source_template(organization, workspace)

    with patch("model_hub.views.experiments.ExperimentRunner"):
        response = auth_client.post(
            f"/model-hub/experiments/{experiment.id}/add-eval/",
            {
                "name": "audit-experiment-copy",
                "template_id": str(source.id),
                "config": {"mapping": {"output": "output_column"}},
                "save_as_template": True,
            },
            format="json",
        )
    assert response.status_code == 200, response.data

    row = _copy_row(
        source, organization, "audit-experiment-copy", "experiment-save-as-template"
    )
    assert row.actor_id == user.id
    assert row.metadata["experiment_id"] == str(experiment.id)
