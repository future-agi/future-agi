"""Unmocked DB-backed API tests for column source filtering, score pagination, and starter template normalization."""

from __future__ import annotations

import uuid

import pytest
from rest_framework import status

from model_hub.models.choices import SourceChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Column, Dataset, Row
from model_hub.models.prompt_base_template import (
    DEFAULT_SAMPLE_PROMPT_TEMPLATES,
    PromptBaseTemplate,
)
from model_hub.models.score import Score
from model_hub.serializers.prompt_base_template import PromptBaseTemplateSerializer


@pytest.mark.django_db
def test_get_column_detail_source_filtering_and_400_for_unknown_source(
    auth_client, organization, workspace
):
    dataset = Dataset.objects.create(
        name="Source Filter Dataset",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
    )
    col_other = Column.objects.create(
        id=uuid.uuid4(),
        name="input_col",
        data_type="text",
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    col_prompt = Column.objects.create(
        id=uuid.uuid4(),
        name="prompt_col",
        data_type="text",
        source=SourceChoices.RUN_PROMPT.value,
        dataset=dataset,
    )
    dataset.column_order = [str(col_other.id), str(col_prompt.id)]
    dataset.save(update_fields=["column_order"])

    url = f"/model-hub/dataset/columns/{dataset.id}/"

    # Stored value source=run_prompt returns only the run_prompt column
    resp_prompt = auth_client.get(f"{url}?source=run_prompt")
    assert resp_prompt.status_code == status.HTTP_200_OK, resp_prompt.content
    names_prompt = [c["name"] for c in resp_prompt.json()["result"]["columns"]]
    assert names_prompt == ["prompt_col"]

    # Enum name source=OTHERS resolves to stored value "others"
    resp_others = auth_client.get(f"{url}?source=OTHERS")
    assert resp_others.status_code == status.HTTP_200_OK, resp_others.content
    names_others = [c["name"] for c in resp_others.json()["result"]["columns"]]
    assert names_others == ["input_col"]

    # Unknown source returns HTTP 400 (never silently falls back to include_prompt)
    resp_bogus = auth_client.get(f"{url}?source=bogus_unknown_source")
    assert resp_bogus.status_code == status.HTTP_400_BAD_REQUEST, resp_bogus.content

    # When source is absent, include_prompt controls default filtering
    resp_default = auth_client.get(url)
    assert resp_default.status_code == status.HTTP_200_OK
    assert [c["name"] for c in resp_default.json()["result"]["columns"]] == [
        "input_col"
    ]

    resp_inc = auth_client.get(f"{url}?include_prompt=true")
    assert resp_inc.status_code == status.HTTP_200_OK
    assert [c["name"] for c in resp_inc.json()["result"]["columns"]] == [
        "input_col",
        "prompt_col",
    ]


@pytest.mark.django_db
def test_score_viewset_pagination_follows_next_and_honors_limit_25(
    auth_client, organization, workspace, user
):
    """Unmocked pagination API test creating >10 scores, following `next` to page 2 (200),
    and verifying `?limit=25` returns 25 items."""
    dataset = Dataset.objects.create(
        name="Score Pagination Dataset",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
    )
    label = AnnotationsLabels.objects.create(
        name="Quality",
        type="text",
        organization=organization,
        workspace=workspace,
    )
    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(26)]
    Score.objects.bulk_create(
        [
            Score(
                source_type="dataset_row",
                dataset_row=row,
                label=label,
                annotator=user,
                value={"value": f"score-{idx}"},
                score_source="human",
                organization=organization,
            )
            for idx, row in enumerate(rows)
        ]
    )

    page1 = auth_client.get("/model-hub/scores/")
    assert page1.status_code == status.HTTP_200_OK, page1.content
    body1 = page1.json()
    assert body1["count"] == 26
    assert len(body1["results"]) == 10
    assert body1["next"]

    page2 = auth_client.get(body1["next"])
    assert page2.status_code == status.HTTP_200_OK, page2.content
    body2 = page2.json()
    assert body2["current_page"] == 2
    assert len(body2["results"]) == 10

    limit25 = auth_client.get("/model-hub/scores/?limit=25")
    assert limit25.status_code == status.HTTP_200_OK, limit25.content
    body25 = limit25.json()
    assert body25["count"] == 26
    assert len(body25["results"]) == 25


@pytest.mark.django_db
def test_prompt_base_template_seed_uses_text_block_content_shape():
    """Seeded starter templates store and serialize message content as
    [{type: 'text', text: ...}] so cards and previews are never blank."""
    created = PromptBaseTemplate.create_default_sample_templates()
    assert len(created) == len(DEFAULT_SAMPLE_PROMPT_TEMPLATES)
    # Idempotent on repeated calls
    assert PromptBaseTemplate.create_default_sample_templates() == []

    for tpl in created:
        serialized = PromptBaseTemplateSerializer(tpl).data
        messages = serialized["prompt_config_snapshot"]["messages"]
        assert len(messages) >= 2
        for msg in messages:
            assert isinstance(msg["content"], list)
            assert msg["content"][0]["type"] == "text"
            assert msg["content"][0]["text"].strip()


@pytest.mark.django_db
def test_prompt_base_template_list_visible_from_non_default_workspace(
    auth_client, organization, user
):
    """AC5: Seeded starter templates are returned by GET /model-hub/prompt-base-templates/
    even when the active workspace is a non-default workspace."""
    from accounts.models import Workspace

    PromptBaseTemplate.create_default_sample_templates()
    non_default_ws = Workspace.objects.create(
        name="Non-Default Prompt WS",
        organization=organization,
        is_default=False,
        created_by=user,
    )

    resp = auth_client.get(
        "/model-hub/prompt-base-templates/",
        {"page_size": 25, "page_number": 0},
        HTTP_X_WORKSPACE_ID=str(non_default_ws.id),
    )
    assert resp.status_code == status.HTTP_200_OK, resp.content
    body = resp.json()
    result = body.get("result") or {}
    items = (
        result["data"]
        if isinstance(result, dict) and "data" in result
        else result.get("templates")
        if isinstance(result, dict) and "templates" in result
        else body.get("results") or []
    )
    assert len(items) >= 6
