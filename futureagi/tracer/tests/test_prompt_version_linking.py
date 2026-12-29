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
        )
        v12 = PromptVersion.objects.create(
            original_template=template,
            template_version="v12",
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

    def test_ingest_links_span_to_own_workspace_version(self):
        from types import SimpleNamespace

        org = Organization.objects.create(name="Multi WS Prompt Org")
        ws_a = Workspace.objects.create(name="WS A", organization=org, is_default=False)
        ws_b = Workspace.objects.create(name="WS B", organization=org, is_default=False)
        tmpl_a = PromptTemplate.objects.create(
            name="support-bot", organization=org, workspace=ws_a
        )
        v_a = PromptVersion.objects.create(
            original_template=tmpl_a, template_version="v1"
        )
        tmpl_b = PromptTemplate.objects.create(
            name="support-bot", organization=org, workspace=ws_b
        )
        v_b = PromptVersion.objects.create(
            original_template=tmpl_b, template_version="v1"
        )
        assert v_a.id != v_b.id

        proj_a = SimpleNamespace(workspace=ws_a, workspace_id=ws_a.id)
        proj_b = SimpleNamespace(workspace=ws_b, workspace_id=ws_b.id)
        parsed_a = {
            "project": proj_a,
            "observation_span": {"observation_type": "llm"},
            "prompt_details": {
                "prompt_template_name": "support-bot",
                "prompt_template_version": "v1",
                "prompt_template_label": None,
            },
        }
        parsed_b = {
            "project": proj_b,
            "observation_span": {"observation_type": "llm"},
            "prompt_details": {
                "prompt_template_name": "support-bot",
                "prompt_template_version": "v1",
                "prompt_template_label": None,
            },
        }

        cache = _fetch_prompt_versions([parsed_a, parsed_b], org.id)
        span_a: dict = {}
        span_b: dict = {}
        _link_prompt_version(span_a, parsed_a, cache, org.id)
        _link_prompt_version(span_b, parsed_b, cache, org.id)
        assert span_a["prompt_version_id"] == str(v_a.id)
        assert span_b["prompt_version_id"] == str(v_b.id)

    def test_label_ingest_links_own_workspace_version(self):
        from types import SimpleNamespace

        org = Organization.objects.create(name="Multi WS Label Org")
        ws_a = Workspace.objects.create(name="WS A", organization=org, is_default=False)
        ws_b = Workspace.objects.create(name="WS B", organization=org, is_default=False)
        tmpl_a = PromptTemplate.objects.create(
            name="support-bot", organization=org, workspace=ws_a
        )
        v_a = PromptVersion.objects.create(
            original_template=tmpl_a, template_version="v1"
        )
        lbl_a = PromptLabel.no_workspace_objects.create(
            name="Production",
            organization=org,
            workspace=ws_a,
            type=LabelTypeChoices.CUSTOM.value,
        )
        v_a.labels.add(lbl_a)

        tmpl_b = PromptTemplate.objects.create(
            name="support-bot", organization=org, workspace=ws_b
        )
        v_b = PromptVersion.objects.create(
            original_template=tmpl_b, template_version="v1"
        )
        lbl_b = PromptLabel.no_workspace_objects.create(
            name="Production",
            organization=org,
            workspace=ws_b,
            type=LabelTypeChoices.CUSTOM.value,
        )
        v_b.labels.add(lbl_b)

        parsed_a = {
            "project": SimpleNamespace(workspace=ws_a, workspace_id=ws_a.id),
            "observation_span": {"observation_type": "llm"},
            "prompt_details": {
                "prompt_template_name": "support-bot",
                "prompt_template_version": None,
                "prompt_template_label": "Production",
            },
        }
        cache = _fetch_prompt_versions([parsed_a], org.id)
        span_a: dict = {}
        _link_prompt_version(span_a, parsed_a, cache, org.id)
        assert span_a["prompt_version_id"] == str(v_a.id)
        assert span_a["prompt_label_id"] == str(lbl_a.id)

    def test_default_workspace_prefers_own_template_and_none_excludes_non_default(self):
        org = Organization.objects.create(name="Default WS Pref Org")
        ws_default = Workspace.objects.create(
            name="Default", organization=org, is_default=True
        )
        ws_other = Workspace.objects.create(
            name="Other", organization=org, is_default=False
        )
        tmpl_def = PromptTemplate.objects.create(
            name="support-bot", organization=org, workspace=ws_default
        )
        v_def = PromptVersion.objects.create(
            original_template=tmpl_def, template_version="v1"
        )
        tmpl_null = PromptTemplate.objects.create(
            name="support-bot", organization=org, workspace=None
        )
        v_null = PromptVersion.objects.create(
            original_template=tmpl_null, template_version="v1"
        )
        tmpl_other = PromptTemplate.objects.create(
            name="support-bot", organization=org, workspace=ws_other
        )
        PromptVersion.objects.create(
            original_template=tmpl_other, template_version="v1"
        )

        # Bound default workspace prefers its own template over a newer null-ws row.
        ver_def, _ = resolve_prompt_version_and_label(
            org.id,
            prompt_template_name="support-bot",
            prompt_template_version="v1",
            workspace=ws_default,
        )
        assert ver_def == v_def

        # Unbound workspace sees default + null-ws templates by recency, never ws_other.
        ver_none, _ = resolve_prompt_version_and_label(
            org.id,
            prompt_template_name="support-bot",
            prompt_template_version="v1",
            workspace=None,
        )
        assert ver_none == v_null
