"""Regression tests for upfront API input validation on KB uploads, annotation labels, and prompt drafts."""

from __future__ import annotations

import io
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError

from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.serializers.develop_annotations import AnnotationsLabelsSerializer
from model_hub.views.develop_dataset import CreateKnowledgeBaseView
from model_hub.views.prompt_template import PromptTemplateViewSet

# ---------------------------------------------------------------------------
# Knowledge base upload rejects unsupported file extensions up front
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filename", ["data.csv", "payload.json", "script.exe", "README"]
)
def test_kb_is_file_readable_rejects_unsupported_extensions(filename):
    view = CreateKnowledgeBaseView()
    file_obj = io.BytesIO(b"col1,col2\n1,2\n")
    file_obj.name = filename

    result = view.is_file_readable(file_obj)

    assert result["status"] is False
    assert "Unsupported file type" in result["error"]


def test_kb_is_file_readable_accepts_non_empty_txt():
    view = CreateKnowledgeBaseView()
    file_obj = io.BytesIO(b"hello world knowledge base content")
    file_obj.name = "notes.txt"

    result = view.is_file_readable(file_obj)

    assert result == {"status": True}


# ---------------------------------------------------------------------------
# Annotation labels reject empty settings for types that require settings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label_type",
    [
        AnnotationTypeChoices.CATEGORICAL.value,
        AnnotationTypeChoices.NUMERIC.value,
        AnnotationTypeChoices.TEXT.value,
        AnnotationTypeChoices.STAR.value,
    ],
)
@pytest.mark.parametrize("empty_settings", [{}, None])
def test_annotation_label_rejects_empty_settings_for_configured_types(
    label_type, empty_settings
):
    label = AnnotationsLabels(
        name="bad-label",
        type=label_type,
        settings=empty_settings,
    )
    with pytest.raises(ValidationError):
        label.validate_settings(require_non_empty=True)

    serializer = AnnotationsLabelsSerializer(
        data={"name": "bad-label", "type": label_type, "settings": empty_settings}
    )
    assert not serializer.is_valid()
    assert "settings" in serializer.errors


def test_annotation_label_allows_empty_settings_for_thumbs_up_down():
    label = AnnotationsLabels(
        name="thumbs",
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        settings={},
    )
    label.validate_settings(require_non_empty=True)
    serializer = AnnotationsLabelsSerializer(
        data={
            "name": "thumbs",
            "type": AnnotationTypeChoices.THUMBS_UP_DOWN.value,
            "settings": {},
        }
    )
    assert serializer.is_valid(), serializer.errors


# ---------------------------------------------------------------------------
# Prompt create-draft rejects missing/empty prompt_config before DB writes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_config", [None, [], "not-a-list", {}])
def test_prompt_create_draft_rejects_missing_or_empty_prompt_config_without_writing(
    bad_config,
):
    view = PromptTemplateViewSet()
    data = {"name": "orphan-check"}
    if bad_config is not None:
        data["prompt_config"] = bad_config
    request = SimpleNamespace(
        method="POST",
        data=data,
        user=SimpleNamespace(
            id=uuid.uuid4(), organization=SimpleNamespace(id=uuid.uuid4())
        ),
        organization=SimpleNamespace(id=uuid.uuid4()),
        workspace=SimpleNamespace(id=uuid.uuid4()),
        headers={},
    )
    view.request = request

    with (
        patch(
            "model_hub.views.prompt_template.PromptTemplate.objects.create"
        ) as mock_create_tpl,
        patch(
            "model_hub.views.prompt_template.PromptVersion.objects.create"
        ) as mock_create_ver,
        patch("model_hub.views.prompt_template.logger.exception") as mock_log_exc,
    ):
        response = view.create_draft(request)

    assert response.status_code == 400
    mock_create_tpl.assert_not_called()
    mock_create_ver.assert_not_called()
    mock_log_exc.assert_not_called()
