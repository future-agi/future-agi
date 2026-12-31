from unittest.mock import Mock

import pytest
from rest_framework import status

from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.serializers.contracts import (
    OptimizeDatasetKnowledgeBaseRequestSerializer,
    OptimizeDatasetMutationRequestSerializer,
)
from model_hub.tests.test_optimize_dataset_contracts import (
    create_ai_model,
    create_metric,
)
from model_hub.views import optimize_dataset

UNAVAILABLE_MESSAGE = "RAG prompt optimization is not available."


@pytest.fixture
def rag_job(monkeypatch):
    job = Mock()
    monkeypatch.setattr(optimize_dataset.rag_prompt_optimzer, "apply_async", job)
    return job


def optimization_payload(model, metric, optimize_type):
    return {
        "name": "Legacy prompt optimization",
        "start_date": "2026-01-01T00:00:00Z",
        "end_date": "2026-01-02T00:00:00Z",
        "model": str(model.id),
        "optimize_type": optimize_type,
        "environment": OptimizeDataset.EnvTypes.TRAINING,
        "version": "v1",
        "metrics": [str(metric.id)],
        "prompt": "Answer {{input}}",
        "variables": {"input": "question"},
    }


@pytest.mark.django_db
@pytest.mark.parametrize("optimize_type", ["RagPromptTemplate", "RAG_PROMPT_TEMPLATE"])
def test_rag_optimization_returns_unavailable(
    auth_client, organization, workspace, rag_job, optimize_type
):
    model = create_ai_model(organization, workspace)
    metric = create_metric(model)
    payload = optimization_payload(model, metric, optimize_type)
    serializer = OptimizeDatasetMutationRequestSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["optimize_type"] == optimize_type

    response = auth_client.post(
        f"/model-hub/optimize-dataset/{model.id}/", payload, format="json"
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
    assert response.json()["message"] == UNAVAILABLE_MESSAGE
    assert not OptimizeDataset.no_workspace_objects.filter(model=model).exists()
    rag_job.assert_not_called()


@pytest.mark.django_db
def test_knowledge_base_optimization_returns_unavailable_without_scheduling(
    auth_client, rag_job
):
    payload = {
        "name": "Unavailable knowledge base optimization",
        "knowledge_base_metrics": ["Score the output."],
        "knowledge_base_filters": ["topic"],
        "prompt": "Answer {{input}}",
        "variables": {"input": "question"},
    }
    serializer = OptimizeDatasetKnowledgeBaseRequestSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    previous_count = OptimizeDataset.no_workspace_objects.count()

    response = auth_client.post(
        "/model-hub/optimize-dataset/knowledge-base/", payload, format="json"
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
    assert response.json()["message"] == UNAVAILABLE_MESSAGE
    assert OptimizeDataset.no_workspace_objects.count() == previous_count
    rag_job.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("run_status", ["pending", "running"])
def test_queued_rag_optimization_records_unavailable_without_raising(
    organization, workspace, run_status
):
    optimization = OptimizeDataset.no_workspace_objects.create(
        name="Queued RAG optimization",
        organization=organization,
        workspace=workspace,
        optimize_type=OptimizeDataset.OptimizeType.RAG_TEMPLATE,
        environment=OptimizeDataset.EnvTypes.CORPUS,
        version="",
        prompt="Answer {{input}}",
        criteria_breakdown=["Score the output."],
        status=run_status,
    )

    optimize_dataset.rag_prompt_optimzer.run_sync(str(optimization.id))

    optimization.refresh_from_db()
    assert optimization.status == OptimizeDataset.StatusType.FAILED
    assert optimization.error_message == UNAVAILABLE_MESSAGE
    assert optimization.optimized_k_prompts is None


@pytest.mark.django_db
def test_template_optimization_is_refused_for_its_own_reason(
    auth_client, organization, workspace, rag_job
):
    model = create_ai_model(organization, workspace)
    metric = create_metric(model)
    payload = optimization_payload(model, metric, OptimizeDataset.OptimizeType.TEMPLATE)

    response = auth_client.post(
        f"/model-hub/optimize-dataset/{model.id}/", payload, format="json"
    )

    # It optimized a model's logged events, a store that is retired.
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
    assert response.json()["message"] == optimize_dataset.EVENT_OPTIMIZATION_UNAVAILABLE
    assert not OptimizeDataset.no_workspace_objects.filter(model=model).exists()
    rag_job.assert_not_called()
