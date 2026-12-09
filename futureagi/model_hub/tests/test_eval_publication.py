"""Database regressions for naming and first publication.

Requires the normal Django/Postgres harness. Do not substitute a mocked ORM
for these rollback, scope, and snapshot assertions.
"""

from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.views.separate_evals import (
    EvalTemplateCreateV2View,
    EvalTemplateDetailView,
    EvalTemplateUpdateView,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def invoke(user, organization, workspace):
    def call(view, method, payload=None, template=None):
        request = getattr(APIRequestFactory(), method)(
            "/", payload or {}, format="json"
        )
        force_authenticate(request, user=user)
        request.organization = organization
        request.workspace = workspace
        kwargs = {"template_id": template.pk} if template else {}
        return view.as_view()(request, **kwargs)

    return call


@pytest.fixture
def draft(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="draft-original",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        visible_ui=False,
        eval_type="code",
        config={"eval_type_id": "CustomCodeEval", "code": "return True"},
        criteria="return True",
        model="",
    )


def publish(invoke, draft, **payload):
    return invoke(
        EvalTemplateUpdateView,
        "put",
        {"publish": True, **payload},
        draft,
    )


def assert_unpublished(draft):
    draft.refresh_from_db()
    assert draft.name == "draft-original"
    assert draft.visible_ui is False
    assert draft.criteria == "return True"
    assert draft.config == {"eval_type_id": "CustomCodeEval", "code": "return True"}
    assert EvalTemplateVersion.objects.filter(eval_template=draft).count() == 0


@pytest.mark.parametrize("name", ["-eval", "eval_", "eval_-name", "eval-_name"])
def test_publish_rejects_separator_names(invoke, draft, name):
    response = publish(invoke, draft, name=name)
    assert response.status_code == 400
    expected = (
        "Name cannot contain consecutive separators (_- or -_)."
        if "_-" in name or "-_" in name
        else "Name cannot start or end with hyphens (-) or underscores (_)."
    )
    assert response.data["result"] == expected
    assert_unpublished(draft)


@pytest.mark.parametrize("supply_name", [False, True])
def test_publish_validates_unchanged_legacy_name(invoke, draft, supply_name):
    # Historical rows can predate model validation; seed that state explicitly.
    EvalTemplate.no_workspace_objects.filter(pk=draft.pk).update(name="invalid_-name")
    draft.refresh_from_db()
    payload = {"name": draft.name} if supply_name else {}
    response = publish(invoke, draft, **payload)
    assert response.status_code == 400
    assert response.data["result"] == (
        "Name cannot contain consecutive separators (_- or -_)."
    )
    draft.refresh_from_db()
    assert draft.name == "invalid_-name"
    assert draft.visible_ui is False
    assert not EvalTemplateVersion.objects.filter(eval_template=draft).exists()


@pytest.mark.parametrize("collision", ["system", "workspace", "own", "unchanged"])
def test_publish_refuses_reserved_name(invoke, draft, organization, user, collision):
    workspace = Workspace.no_workspace_objects.create(
        organization=organization, name="neighbor", created_by=user
    )
    name = draft.name if collision == "unchanged" else "reserved_eval"
    # bulk_create also represents a historical collision with an unchanged name.
    EvalTemplate.no_workspace_objects.bulk_create(
        [
            EvalTemplate(
                name=name,
                organization=None if collision == "system" else organization,
                workspace=None
                if collision == "system"
                else (
                    draft.workspace if collision in {"own", "unchanged"} else workspace
                ),
                owner=(
                    OwnerChoices.SYSTEM.value
                    if collision == "system"
                    else OwnerChoices.USER.value
                ),
            )
        ]
    )
    response = publish(invoke, draft, name=name)
    assert response.status_code == 400
    assert response.data["result"] == "An evaluation with this name already exists."
    assert_unpublished(draft)


def test_name_from_another_organization_is_available(invoke, draft):
    other = Organization.objects.create(name="other-organization")
    EvalTemplate.no_workspace_objects.create(
        name="available_eval", organization=other, owner=OwnerChoices.USER.value
    )
    response = publish(invoke, draft, name="available_eval", code="return False")
    assert response.status_code == 200
    assert response.data["result"] == {
        "id": str(draft.pk),
        "name": "available_eval",
        "updated": True,
    }
    draft.refresh_from_db()
    assert draft.visible_ui is True
    version = EvalTemplateVersion.objects.get(eval_template=draft)
    assert version.version_number == 1
    assert version.is_default is True
    assert version.criteria == "return False"
    assert version.config_snapshot == draft.config
    assert version.config_snapshot["code"] == "return False"
    assert version.config_snapshot["eval_type_id"] == "CustomCodeEval"
    assert version.organization_id == draft.organization_id
    assert version.workspace_id == draft.workspace_id
    again = publish(invoke, draft, name="available_eval")
    assert again.status_code == 200
    assert EvalTemplateVersion.objects.filter(eval_template=draft).count() == 1


@pytest.mark.parametrize("boundary", ["organization", "workspace"])
@pytest.mark.parametrize("method", ["get", "put"])
def test_foreign_template_is_not_readable_or_writable(
    invoke, draft, organization, user, boundary, method
):
    other_org = (
        Organization.objects.create(name="other-organization")
        if boundary == "organization"
        else organization
    )
    other_space = Workspace.no_workspace_objects.create(
        organization=other_org, name="other-workspace", created_by=user
    )
    draft.organization = other_org
    draft.workspace = other_space
    draft.save(update_fields=["organization", "workspace"])
    view = EvalTemplateDetailView if method == "get" else EvalTemplateUpdateView
    response = invoke(view, method, {"name": "changed", "publish": True}, draft)
    assert response.status_code == 404
    assert_unpublished(draft)


def test_failed_snapshot_rolls_back_publication(invoke, draft):
    with patch.object(
        EvalTemplateVersion.objects, "create_version", side_effect=RuntimeError
    ):
        response = publish(invoke, draft, name="available_eval", code="return False")
    assert response.status_code == 400
    assert response.data["result"] == "Evaluation template could not be updated"
    assert_unpublished(draft)


def test_failed_initial_snapshot_leaves_no_template(invoke):
    with patch.object(
        EvalTemplateVersion.objects, "create_version", side_effect=RuntimeError
    ):
        response = invoke(
            EvalTemplateCreateV2View,
            "post",
            {"name": "atomic_eval", "eval_type": "code", "code": "return True"},
        )
    assert response.status_code == 400
    assert response.data["result"] == "Evaluation template could not be created"
    assert not EvalTemplate.no_workspace_objects.filter(name="atomic_eval").exists()


def test_draft_create_and_detail_report_no_version(invoke):
    response = invoke(EvalTemplateCreateV2View, "post", {"is_draft": True})
    assert response.status_code == 200
    result = response.data["result"]
    assert result["version"] == "Draft"
    template = EvalTemplate.no_workspace_objects.get(pk=result["id"])
    assert template.visible_ui is False
    assert EvalTemplateVersion.objects.filter(eval_template=template).count() == 0
    detail = invoke(EvalTemplateDetailView, "get", template=template)
    assert detail.status_code == 200
    assert detail.data["result"]["version_count"] == 0
    assert detail.data["result"]["current_version"] == "Draft"


def test_detail_counts_only_live_versions(invoke, draft, user):
    version = EvalTemplateVersion.objects.create_version(
        eval_template=draft,
        user=user,
        organization=draft.organization,
        workspace=draft.workspace,
    )
    version.deleted = True
    version.save(update_fields=["deleted"])
    response = invoke(EvalTemplateDetailView, "get", template=draft)
    assert response.status_code == 200
    assert response.data["result"]["version_count"] == 0
    assert response.data["result"]["current_version"] == "Draft"


@pytest.mark.parametrize("method", ["post", "put"])
def test_unknown_fields_are_refused(invoke, draft, method):
    view = EvalTemplateCreateV2View if method == "post" else EvalTemplateUpdateView
    response = invoke(
        view, method, {"unexpected": "value"}, draft if method == "put" else None
    )
    assert response.status_code == 400
    assert_unpublished(draft)
