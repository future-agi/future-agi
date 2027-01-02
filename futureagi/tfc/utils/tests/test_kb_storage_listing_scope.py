"""Knowledge base storage listing is scoped to the caller's organization."""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from evaluations.engine.instance import create_eval_instance
from model_hub.models.choices import (
    AnnotationTypeChoices,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_annotations import Annotations, AnnotationsLabels
from model_hub.models.develop_dataset import (
    Column,
    Dataset,
    Files,
    KnowledgeBaseFile,
    Row,
)
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils import auto_annotate
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    restored_workspace_context,
)
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage import get_file_from_s3
from tracer.models.project import Project

pytestmark = pytest.mark.django_db


def _make_storage_client(kb_id):
    """A storage with one file of the knowledge base that is completely read in."""
    file = Files.objects.create(name="doc.pdf", status=StatusType.COMPLETED.value)
    KnowledgeBaseFile.no_workspace_objects.get(pk=kb_id).files.add(file)
    client = Mock()
    client.key = f"knowledge-base/{kb_id}/{file.pk}.pdf"
    client.bucket_exists.return_value = True
    client.list_objects.return_value = [SimpleNamespace(object_name=client.key)]
    return client


@pytest.fixture
def kb_tenants():
    clear_workspace_context()
    org_a = Organization.objects.create(name="KB Listing Org A")
    org_b = Organization.objects.create(name="KB Listing Org B")
    org_no_ws = Organization.objects.create(name="KB Listing Org No WS")

    user_a = User.objects.create_user(
        email=f"kb-a-{uuid.uuid4().hex[:8]}@example.test",
        name="Org A User",
        organization=org_a,
    )
    user_b = User.objects.create_user(
        email=f"kb-b-{uuid.uuid4().hex[:8]}@example.test",
        name="Org B User",
        organization=org_b,
    )

    ws_a_default = Workspace.objects.create(
        name="Org A Default",
        organization=org_a,
        is_default=True,
        is_active=True,
        created_by=user_a,
    )
    ws_a_sibling = Workspace.objects.create(
        name="Org A Sibling",
        organization=org_a,
        is_default=False,
        is_active=True,
        created_by=user_a,
    )
    ws_a_inactive = Workspace.objects.create(
        name="Org A Inactive",
        organization=org_a,
        is_default=False,
        is_active=False,
        created_by=user_a,
    )
    ws_b_default = Workspace.objects.create(
        name="Org B Default",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=user_b,
    )

    kb_a_default = KnowledgeBaseFile.no_workspace_objects.create(
        name="Org A Default KB",
        organization=org_a,
        workspace=ws_a_default,
        created_by="Test User",
    )
    kb_a_legacy = KnowledgeBaseFile.no_workspace_objects.create(
        name="Org A Legacy KB",
        organization=org_a,
        workspace=ws_a_default,
        created_by="Test User",
    )
    KnowledgeBaseFile.no_workspace_objects.filter(pk=kb_a_legacy.pk).update(
        workspace=None,
    )
    kb_a_sibling = KnowledgeBaseFile.no_workspace_objects.create(
        name="Org A Sibling KB",
        organization=org_a,
        workspace=ws_a_sibling,
        created_by="Test User",
    )
    kb_a_inactive = KnowledgeBaseFile.no_workspace_objects.create(
        name="Org A Inactive KB",
        organization=org_a,
        workspace=ws_a_inactive,
        created_by="Test User",
    )
    kb_a_deleted = KnowledgeBaseFile.no_workspace_objects.create(
        name="Org A Deleted KB",
        organization=org_a,
        workspace=ws_a_default,
        created_by="Test User",
    )
    KnowledgeBaseFile.no_workspace_objects.filter(pk=kb_a_deleted.pk).update(
        deleted=True,
    )
    kb_b = KnowledgeBaseFile.no_workspace_objects.create(
        name="Org B KB",
        organization=org_b,
        workspace=ws_b_default,
        created_by="Test User",
    )
    kb_no_ws = KnowledgeBaseFile.no_workspace_objects.create(
        name="Org No WS KB",
        organization=org_no_ws,
        created_by="Test User",
    )
    KnowledgeBaseFile.no_workspace_objects.filter(pk=kb_no_ws.pk).update(
        workspace=None,
    )

    yield SimpleNamespace(
        org_a=org_a,
        org_b=org_b,
        org_no_ws=org_no_ws,
        user_a=user_a,
        ws_a_default=ws_a_default,
        ws_a_sibling=ws_a_sibling,
        ws_a_inactive=ws_a_inactive,
        ws_b_default=ws_b_default,
        kb_a_default=kb_a_default,
        kb_a_legacy=kb_a_legacy,
        kb_a_sibling=kb_a_sibling,
        kb_a_inactive=kb_a_inactive,
        kb_a_deleted=kb_a_deleted,
        kb_b=kb_b,
        kb_no_ws=kb_no_ws,
    )
    clear_workspace_context()


def test_get_file_from_s3_lists_files_for_owned_knowledge_bases(kb_tenants):
    cases = [
        (kb_tenants.kb_a_default, kb_tenants.org_a.id, kb_tenants.ws_a_default.id),
        (kb_tenants.kb_a_default, kb_tenants.org_a.id, None),
        (kb_tenants.kb_a_legacy, kb_tenants.org_a.id, kb_tenants.ws_a_default.id),
        (kb_tenants.kb_a_legacy, kb_tenants.org_a.id, None),
        (kb_tenants.kb_a_sibling, kb_tenants.org_a.id, kb_tenants.ws_a_sibling.id),
        (kb_tenants.kb_no_ws, kb_tenants.org_no_ws.id, None),
    ]

    for kb, org_id, ws_id in cases:
        client = _make_storage_client(kb.id)
        expected_key = client.key
        expected_url = f"https://storage.test/{expected_key}?X-Amz-Signature=sig"
        with (
            patch("tfc.utils.storage.get_storage_client", return_value=client),
            patch(
                "tfc.utils.storage.get_presigned_object_url",
                return_value=expected_url,
            ) as presign,
            patch("tfc.utils.storage.get_object_url") as plain_url,
        ):
            urls = get_file_from_s3(
                str(kb.id),
                organization_id=str(org_id),
                workspace_id=str(ws_id) if ws_id else None,
            )

        # Each file comes back as its object key and a short-lived signed URL.
        assert urls == [(expected_key, expected_url)]
        presign.assert_called_once_with(
            UPLOAD_BUCKET_NAME, expected_key, expires=timedelta(hours=1)
        )
        plain_url.assert_not_called()
        client.list_objects.assert_called_once()
        _, call_kwargs = client.list_objects.call_args
        assert call_kwargs["prefix"] == f"knowledge-base/{kb.id}/"
        assert call_kwargs["recursive"] is True


def test_get_file_from_s3_returns_empty_for_other_organization_kb(kb_tenants):
    client = _make_storage_client(kb_tenants.kb_b.id)
    with patch("tfc.utils.storage.get_storage_client", return_value=client) as cli:
        same_org_ws = get_file_from_s3(
            str(kb_tenants.kb_b.id),
            organization_id=str(kb_tenants.org_a.id),
            workspace_id=str(kb_tenants.ws_a_default.id),
        )
        assert same_org_ws == []

        cross_org_ws = get_file_from_s3(
            str(kb_tenants.kb_b.id),
            organization_id=str(kb_tenants.org_a.id),
            workspace_id=str(kb_tenants.ws_b_default.id),
        )
        assert cross_org_ws == []

        no_ws = get_file_from_s3(
            str(kb_tenants.kb_b.id),
            organization_id=str(kb_tenants.org_a.id),
        )
        assert no_ws == []

        with restored_workspace_context(
            organization=kb_tenants.org_b,
            workspace=kb_tenants.ws_b_default,
        ):
            with_ambient_foreign_ctx = get_file_from_s3(
                str(kb_tenants.kb_b.id),
                organization_id=str(kb_tenants.org_a.id),
                workspace_id=str(kb_tenants.ws_a_default.id),
            )
            assert with_ambient_foreign_ctx == []

    cli.assert_not_called()
    client.list_objects.assert_not_called()


def test_get_file_from_s3_rejects_unscoped_sibling_deleted_and_malformed(kb_tenants):
    client = _make_storage_client(kb_tenants.kb_a_default.id)
    denied_calls = [
        # Missing organization fails closed.
        (str(kb_tenants.kb_a_default.id), None, str(kb_tenants.ws_a_default.id)),
        (str(kb_tenants.kb_a_default.id), None, None),
        # Sibling workspace isolation in both directions and with workspace_id=None.
        (
            str(kb_tenants.kb_a_sibling.id),
            str(kb_tenants.org_a.id),
            str(kb_tenants.ws_a_default.id),
        ),
        (str(kb_tenants.kb_a_sibling.id), str(kb_tenants.org_a.id), None),
        (
            str(kb_tenants.kb_a_default.id),
            str(kb_tenants.org_a.id),
            str(kb_tenants.ws_a_sibling.id),
        ),
        (
            str(kb_tenants.kb_a_legacy.id),
            str(kb_tenants.org_a.id),
            str(kb_tenants.ws_a_sibling.id),
        ),
        # Inactive workspace and soft-deleted KB.
        (
            str(kb_tenants.kb_a_inactive.id),
            str(kb_tenants.org_a.id),
            str(kb_tenants.ws_a_inactive.id),
        ),
        (
            str(kb_tenants.kb_a_deleted.id),
            str(kb_tenants.org_a.id),
            str(kb_tenants.ws_a_default.id),
        ),
        # Non-UUID / traversal identifiers and invalid workspace.
        (
            f"../{kb_tenants.kb_a_default.id}",
            str(kb_tenants.org_a.id),
            str(kb_tenants.ws_a_default.id),
        ),
        ("", str(kb_tenants.org_a.id), str(kb_tenants.ws_a_default.id)),
        (str(kb_tenants.kb_a_default.id), str(kb_tenants.org_a.id), "not-a-uuid"),
    ]

    with (
        patch("tfc.utils.storage.get_storage_client", return_value=client) as cli,
        restored_workspace_context(
            organization=kb_tenants.org_a,
            workspace=kb_tenants.ws_a_default,
        ),
    ):
        for kb_id, org_id, ws_id in denied_calls:
            result = get_file_from_s3(
                kb_id,
                organization_id=org_id,
                workspace_id=ws_id,
            )
            assert result == []

    cli.assert_not_called()
    client.list_objects.assert_not_called()


def test_create_eval_instance_passes_org_and_workspace_to_deterministic_evaluator(
    kb_tenants,
):
    det_cfg = {"eval_type_id": "DeterministicEvaluator", "required_keys": ["input"]}
    system_template = EvalTemplate.no_workspace_objects.create(
        name=f"sys-det-{uuid.uuid4().hex[:8]}",
        owner=OwnerChoices.SYSTEM.value,
        eval_type="llm",
        config=dict(det_cfg),
        criteria="Check {{input}}",
        choices=["yes", "no"],
    )
    user_template = EvalTemplate.no_workspace_objects.create(
        name=f"usr-det-{uuid.uuid4().hex[:8]}",
        organization=kb_tenants.org_a,
        workspace=kb_tenants.ws_a_default,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(det_cfg),
        criteria="Check {{input}}",
        choices=["yes", "no"],
    )

    eval_cls = Mock()
    create_eval_instance(
        eval_cls,
        system_template,
        config={"organization_id": str(kb_tenants.org_b.id)},
        kb_id=str(kb_tenants.kb_a_default.id),
        organization_id=str(kb_tenants.org_a.id),
        workspace_id=str(kb_tenants.ws_a_default.id),
        is_futureagi=True,
    )
    kwargs = eval_cls.call_args.kwargs
    assert kwargs["organization_id"] == str(kb_tenants.org_a.id)
    assert kwargs["workspace_id"] == str(kb_tenants.ws_a_default.id)
    assert kwargs["knowledge_base_id"] == str(kb_tenants.kb_a_default.id)

    eval_cls.reset_mock()
    create_eval_instance(
        eval_cls,
        user_template,
        is_futureagi=True,
    )
    user_kwargs = eval_cls.call_args.kwargs
    assert user_kwargs["organization_id"] == str(kb_tenants.org_a.id)
    assert user_kwargs["workspace_id"] == str(kb_tenants.ws_a_default.id)

    eval_cls.reset_mock()
    create_eval_instance(
        eval_cls,
        user_template,
        organization_id=str(kb_tenants.org_b.id),
        is_futureagi=True,
    )
    override_kwargs = eval_cls.call_args.kwargs
    assert override_kwargs["organization_id"] == str(kb_tenants.org_b.id)
    assert override_kwargs["workspace_id"] is None


def test_auto_annotate_passes_tenant_scope_to_deterministic_agent(kb_tenants):
    project = Project.no_workspace_objects.create(
        name="Auto Annotate KB Scope Project",
        organization=kb_tenants.org_a,
        workspace=kb_tenants.ws_a_default,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Auto Annotate KB Scope Dataset",
        organization=kb_tenants.org_a,
        workspace=kb_tenants.ws_a_default,
    )
    label = AnnotationsLabels.no_workspace_objects.create(
        name="Category Label",
        organization=kb_tenants.org_a,
        workspace=kb_tenants.ws_a_default,
        project=project,
        type=AnnotationTypeChoices.CATEGORICAL.value,
        settings={
            "rule_prompt": "Pick one",
            "options": [{"label": "Yes"}, {"label": "No"}],
            "multi_choice": False,
            "auto_annotate": True,
            "strategy": None,
            "inputs": [],
        },
    )
    annotation = Annotations.no_workspace_objects.create(
        name="Auto Annotate KB Scope",
        organization=kb_tenants.org_a,
        workspace=kb_tenants.ws_a_default,
        dataset=dataset,
    )
    annotation.labels.add(label)
    column = Column.no_workspace_objects.create(
        name="Output",
        dataset=dataset,
        source_id=f"{annotation.id}-sourceid-{label.id}",
        source=SourceChoices.ANNOTATION_LABEL.value,
        data_type=DataTypeChoices.TEXT.value,
    )
    annotation.columns.add(column)
    row = Row.no_workspace_objects.create(dataset=dataset, order=0)

    agent = Mock()
    agent.evaluate.return_value = {"choices": "Yes", "explanation": "ok"}
    embeddings = Mock()
    embeddings.inputs_type_list.return_value = []

    with (
        patch.object(
            auto_annotate,
            "DeterministicAgent",
            return_value=agent,
        ) as agent_cls,
        patch.object(auto_annotate, "EmbeddingManager", return_value=embeddings),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch("ee.usage.services.emitter.emit"),
    ):
        runner = auto_annotate.AutoAnnotation(label, annotation)
        runner.generate_annotations(row.id, kb_tenants.org_a)

    agent_cls.assert_called_once_with(
        organization_id=str(kb_tenants.org_a.id),
        workspace_id=str(kb_tenants.ws_a_default.id),
    )


def test_get_file_from_s3_logs_unresolved_kb_ids_only(kb_tenants):
    kb = kb_tenants.kb_a_default
    client = _make_storage_client(kb.id)
    expected_key = client.key
    expected_url = f"https://storage.test/{expected_key}?X-Amz-Signature=sig"
    with (
        capture_logs() as logs,
        patch("tfc.utils.storage.get_storage_client", return_value=client),
        patch(
            "tfc.utils.storage.get_presigned_object_url",
            return_value=expected_url,
        ),
    ):
        foreign_urls = get_file_from_s3(
            str(kb_tenants.kb_b.id),
            organization_id=str(kb_tenants.org_a.id),
            workspace_id=str(kb_tenants.ws_a_default.id),
        )
        assert foreign_urls == []

        no_org_urls = get_file_from_s3(str(kb.id), organization_id=None)
        assert no_org_urls == []

        empty_urls = get_file_from_s3(
            "",
            organization_id=str(kb_tenants.org_a.id),
            workspace_id=str(kb_tenants.ws_a_default.id),
        )
        assert empty_urls == []

        owned_urls = get_file_from_s3(
            str(kb.id),
            organization_id=str(kb_tenants.org_a.id),
            workspace_id=str(kb_tenants.ws_a_default.id),
        )
        assert owned_urls == [(expected_key, expected_url)]

    warnings = [
        entry for entry in logs if entry["event"] == "knowledge_base_scope_unresolved"
    ]
    assert warnings == [
        {
            "event": "knowledge_base_scope_unresolved",
            "log_level": "warning",
            "kb_id": str(kb_tenants.kb_b.id),
            "has_org": True,
        },
        {
            "event": "knowledge_base_scope_unresolved",
            "log_level": "warning",
            "kb_id": str(kb.id),
            "has_org": False,
        },
    ]
    assert kb_tenants.kb_b.name not in str(warnings)
