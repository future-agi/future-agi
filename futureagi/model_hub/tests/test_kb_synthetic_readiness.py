"""Unmocked DB tests for knowledge-base readiness enforcement on synthetic dataset creation."""

from types import SimpleNamespace

import pytest

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Dataset, Files, KnowledgeBaseFile
from model_hub.services.knowledge_base_scope import (
    KnowledgeBaseUnavailable,
    knowledge_base_has_indexed_content,
)
from model_hub.tasks.develop_dataset import _dataset_knowledge_base_id
from model_hub.views.datasets.create.synthetic import _knowledge_base_refusal
from tfc.utils.general_methods import GeneralMethods


@pytest.mark.django_db
class TestKnowledgeBaseSyntheticReadiness:
    def _make_kb(self, organization, workspace, *, kb_status, file_statuses):
        kb = KnowledgeBaseFile.no_workspace_objects.create(
            name=f"KB {kb_status}",
            organization=organization,
            workspace=workspace,
            status=kb_status,
        )
        for idx, st in enumerate(file_statuses):
            f = Files.objects.create(
                name=f"doc_{idx}.txt",
                uploaded_url=f"https://example.test/kb/doc_{idx}.txt",
                status=st,
            )
            kb.files.add(f)
        return kb

    def _make_request(self, user, organization, workspace):
        return SimpleNamespace(
            user=user,
            organization=organization,
            workspace=workspace,
            headers={},
            META={},
        )

    def test_all_failed_kb_refused_by_view_and_task(
        self, user, organization, workspace
    ):
        kb = self._make_kb(
            organization,
            workspace,
            kb_status=StatusType.FAILED.value,
            file_statuses=[StatusType.FAILED.value, StatusType.FAILED.value],
        )
        assert knowledge_base_has_indexed_content(kb) is False

        gm = GeneralMethods()
        req = self._make_request(user, organization, workspace)
        refusal = _knowledge_base_refusal(gm, req, {"kb_id": str(kb.id)})
        assert refusal is not None
        assert refusal.status_code == 400

        ds = Dataset.no_workspace_objects.create(
            name="Synth DS Failed KB",
            organization=organization,
            workspace=workspace,
        )
        with pytest.raises(KnowledgeBaseUnavailable):
            _dataset_knowledge_base_id(str(kb.id), ds.id, organization.id)

    def test_processing_kb_refused_by_view_and_task(
        self, user, organization, workspace
    ):
        kb = self._make_kb(
            organization,
            workspace,
            kb_status=StatusType.PROCESSING.value,
            file_statuses=[StatusType.PROCESSING.value],
        )
        assert knowledge_base_has_indexed_content(kb) is False

        gm = GeneralMethods()
        req = self._make_request(user, organization, workspace)
        refusal = _knowledge_base_refusal(gm, req, {"kb_id": str(kb.id)})
        assert refusal is not None
        assert refusal.status_code == 400

    def test_partial_completed_and_completed_kbs_allowed(
        self, user, organization, workspace
    ):
        mixed = self._make_kb(
            organization,
            workspace,
            kb_status=StatusType.PARTIAL_COMPLETED.value,
            file_statuses=[StatusType.COMPLETED.value, StatusType.FAILED.value],
        )
        completed = self._make_kb(
            organization,
            workspace,
            kb_status=StatusType.COMPLETED.value,
            file_statuses=[StatusType.COMPLETED.value],
        )
        gm = GeneralMethods()
        req = self._make_request(user, organization, workspace)
        ds = Dataset.no_workspace_objects.create(
            name="Synth DS Ready KB",
            organization=organization,
            workspace=workspace,
        )
        for kb in (mixed, completed):
            assert knowledge_base_has_indexed_content(kb) is True
            assert _knowledge_base_refusal(gm, req, {"kb_id": str(kb.id)}) is None
            assert _dataset_knowledge_base_id(
                str(kb.id), ds.id, organization.id
            ) == str(kb.id)
