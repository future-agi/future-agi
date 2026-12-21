"""Tests ensuring org-level rows keep a null workspace across saves and deletes."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation, StatusChoices
from model_hub.models.kb import KnowledgeBase
from model_hub.tasks.develop_dataset import remove_kb_files
from model_hub.views.kb import KnowledgeBaseViewSet
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.utils.base_model import WorkspaceAutoAssignMixin

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean_workspace_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


def _make_org_and_workspace():
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"Org {suffix}")
    ws = Workspace.objects.create(
        name=f"WS {suffix}",
        organization=org,
        is_default=True,
    )
    return org, ws


def _make_user(org):
    suffix = uuid.uuid4().hex[:8]
    return User.objects.create(
        email=f"user-{suffix}@example.com",
        name="Test User",
        organization=org,
        is_active=True,
    )


def test_workspace_auto_assign_mixin_honors_opt_out():
    org, ws = _make_org_and_workspace()

    class _Base:
        saved = False

        def save(self, *args, **kwargs):
            self.saved = True

    class _Sample(WorkspaceAutoAssignMixin, _Base):
        disable_auto_workspace_assignment = True
        pk = None
        workspace = None
        workspace_id = None

    sample = _Sample()
    set_workspace_context(workspace=ws, organization=org)
    sample.save()

    assert sample.saved is True
    assert sample.workspace is None


def test_base_model_save_honors_disable_auto_workspace_assignment():
    org, ws = _make_org_and_workspace()
    set_workspace_context(workspace=ws, organization=org)

    template = EvalTemplate(
        name=f"org-template-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=None,
    )
    template.disable_auto_workspace_assignment = True
    template.save()

    refreshed = EvalTemplate.all_objects.get(pk=template.pk)
    assert refreshed.workspace_id is None


def test_base_model_delete_preserves_null_workspace():
    org, ws = _make_org_and_workspace()
    kb = KnowledgeBase.all_objects.create(
        name="Org KB",
        chunk_size=512,
        organization=org,
        workspace=None,
    )
    assert kb.workspace_id is None

    set_workspace_context(workspace=ws, organization=org)
    kb.delete()

    refreshed = KnowledgeBase.all_objects.get(pk=kb.pk)
    assert refreshed.deleted is True
    assert refreshed.workspace_id is None


def test_kb_viewset_destroy_preserves_null_workspace():
    org, ws = _make_org_and_workspace()
    user = _make_user(org)
    kb = KnowledgeBase.all_objects.create(
        name="Org KB Destroy",
        chunk_size=512,
        organization=org,
        workspace=None,
    )

    factory = APIRequestFactory()
    request = factory.delete(f"/model-hub/kb/{kb.id}/")
    force_authenticate(request, user=user)
    view = KnowledgeBaseViewSet()
    view.request = request
    view.kwargs = {"pk": str(kb.id)}
    view.get_object = lambda: kb

    set_workspace_context(workspace=ws, organization=org)
    response = view.destroy(request)

    assert response.status_code == 204
    refreshed = KnowledgeBase.all_objects.get(pk=kb.pk)
    assert refreshed.deleted is True
    assert refreshed.workspace_id is None


@pytest.mark.django_db(transaction=True)
def test_remove_kb_files_preserves_null_workspace_on_success_and_error():
    org, ws = _make_org_and_workspace()
    kb_ok = KnowledgeBaseFile.all_objects.create(
        name="Org KB File OK",
        organization=org,
        workspace=None,
    )
    kb_err = KnowledgeBaseFile.all_objects.create(
        name="Org KB File Err",
        organization=org,
        workspace=None,
    )

    set_workspace_context(workspace=ws, organization=org)

    with (
        patch(
            "model_hub.tasks.develop_dataset.remove_from_kb",
            return_value=[],
        ),
        patch(
            "model_hub.tasks.develop_dataset.KBIndexer",
            return_value=SimpleNamespace(remove_all_chunks_from_kb=lambda *a: None),
        ),
    ):
        remove_kb_files(files=None, org=org.id, kb_id=[kb_ok.id])

    refreshed_ok = KnowledgeBaseFile.all_objects.get(pk=kb_ok.pk)
    assert refreshed_ok.status == StatusType.PROCESSING.value
    assert refreshed_ok.workspace_id is None

    with patch(
        "model_hub.tasks.develop_dataset.remove_from_kb",
        side_effect=RuntimeError("boom"),
    ):
        remove_kb_files(files=None, org=org.id, kb_id=[kb_err.id])

    refreshed_err = KnowledgeBaseFile.all_objects.get(pk=kb_err.pk)
    assert refreshed_err.status == StatusType.FAILED.value
    assert refreshed_err.workspace_id is None

    with patch(
        "model_hub.tasks.develop_dataset.Files.objects.filter",
        side_effect=RuntimeError("outer boom"),
    ):
        remove_kb_files(files=["missing-file-id"], org=org.id, kb_id=str(kb_ok.id))

    refreshed_outer = KnowledgeBaseFile.all_objects.get(pk=kb_ok.pk)
    assert refreshed_outer.status == StatusType.FAILED.value
    assert refreshed_outer.workspace_id is None


def test_evaluation_update_with_result_preserves_null_workspace():
    org, ws = _make_org_and_workspace()
    user = _make_user(org)
    template = EvalTemplate.all_objects.create(
        name=f"eval-tpl-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=None,
    )
    evaluation = Evaluation.all_objects.create(
        user=user,
        organization=org,
        workspace=None,
        eval_template=template,
    )
    assert evaluation.workspace_id is None

    set_workspace_context(workspace=ws, organization=org)
    evaluation.update_with_result({"data": {"score": 1}, "reason": "passed"})

    refreshed = Evaluation.all_objects.get(pk=evaluation.pk)
    assert refreshed.status == StatusChoices.COMPLETED
    assert refreshed.workspace_id is None
