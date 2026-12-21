"""Tests for prompt version and label attribution during trace ingest."""

from __future__ import annotations

import pytest

from accounts.models import Organization, Workspace
from model_hub.models.prompt_label import LabelTypeChoices, PromptLabel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tracer.utils.prompt_linking import resolve_prompt_version_and_label
from tracer.utils.trace_ingestion import _fetch_prompt_versions, _link_prompt_version


@pytest.mark.django_db
class TestPromptVersionLinking:
    @pytest.fixture
    def prompt_setup(self):
        org = Organization.objects.create(name="Prompt Link Org")
        ws = Workspace.objects.create(name="Default", organization=org, is_default=True)
        template = PromptTemplate.objects.create(
            name="support-reply",
            organization=org,
            workspace=ws,
        )
        v11 = PromptVersion.objects.create(
            original_template=template,
            template_version="v11",
            organization=org,
            workspace=ws,
        )
        v12 = PromptVersion.objects.create(
            original_template=template,
            template_version="v12",
            organization=org,
            workspace=ws,
        )
        prod_label = PromptLabel.no_workspace_objects.create(
            name="Production",
            organization=org,
            workspace=ws,
            type=LabelTypeChoices.CUSTOM.value,
        )
        # Production has moved from v11 to v12.
        v12.labels.add(prod_label)
        return org, template, v11, v12, prod_label

    def test_links_by_name_and_version_without_label(self, prompt_setup):
        org, _template, v11, _v12, _prod_label = prompt_setup
        parsed = {
            "observation_span": {"observation_type": "llm"},
            "prompt_details": {
                "prompt_template_name": "support-reply",
                "prompt_template_version": "v11",
                "prompt_template_label": None,
            },
        }

        version, label = resolve_prompt_version_and_label(
            org.id,
            prompt_template_name="support-reply",
            prompt_template_version="v11",
            prompt_template_label=None,
        )
        assert version == v11
        assert label is None

        cache = _fetch_prompt_versions([parsed], org.id)
        span_data: dict = {}
        _link_prompt_version(span_data, parsed, cache, org.id)
        assert span_data["prompt_version_id"] == str(v11.id)
        assert "prompt_label_id" not in span_data

    def test_links_exact_version_after_label_moves_and_records_observed_label(
        self, prompt_setup
    ):
        org, _template, v11, _v12, prod_label = prompt_setup
        parsed = {
            "observation_span": {"observation_type": "llm"},
            "prompt_details": {
                "prompt_template_name": "support-reply",
                "prompt_template_version": "v11",
                "prompt_template_label": "Production",
            },
        }

        version, label = resolve_prompt_version_and_label(
            org.id,
            prompt_template_name="support-reply",
            prompt_template_version="v11",
            prompt_template_label="Production",
        )
        assert version == v11
        assert label == prod_label

        cache = _fetch_prompt_versions([parsed], org.id)
        span_data: dict = {}
        _link_prompt_version(span_data, parsed, cache, org.id)
        assert span_data["prompt_version_id"] == str(v11.id)
        assert span_data["prompt_label_id"] == str(prod_label.id)

    def test_links_current_label_holder_when_no_version_sent(self, prompt_setup):
        org, _template, _v11, v12, prod_label = prompt_setup
        parsed = {
            "observation_span": {"observation_type": "llm"},
            "prompt_details": {
                "prompt_template_name": "support-reply",
                "prompt_template_version": None,
                "prompt_template_label": "Production",
            },
        }

        version, label = resolve_prompt_version_and_label(
            org.id,
            prompt_template_name="support-reply",
            prompt_template_version=None,
            prompt_template_label="Production",
        )
        assert version == v12
        assert label == prod_label

        cache = _fetch_prompt_versions([parsed], org.id)
        span_data: dict = {}
        _link_prompt_version(span_data, parsed, cache, org.id)
        assert span_data["prompt_version_id"] == str(v12.id)
        assert span_data["prompt_label_id"] == str(prod_label.id)

    def test_missing_label_row_with_version_links_version_without_raising(
        self, prompt_setup
    ):
        org, _template, v11, _v12, _prod_label = prompt_setup
        parsed = {
            "observation_span": {"observation_type": "llm"},
            "prompt_details": {
                "prompt_template_name": "support-reply",
                "prompt_template_version": "v11",
                "prompt_template_label": "NonexistentLabel",
            },
        }

        cache = _fetch_prompt_versions([parsed], org.id)
        span_data: dict = {}
        _link_prompt_version(span_data, parsed, cache, org.id)
        assert span_data["prompt_version_id"] == str(v11.id)
        assert "prompt_label_id" not in span_data
