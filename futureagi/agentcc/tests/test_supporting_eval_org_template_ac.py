"""Tests for OpenAI custom dict credential forwarding, org setup name sync, and prompt template content normalization."""

from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model

from accounts.models import Organization
from model_hub.models.prompt_base_template import PromptBaseTemplate
from model_hub.serializers.prompt_base_template import PromptBaseTemplateSerializer

User = get_user_model()


class TestOpenAICustomDictCredential:
    def test_openai_dict_credential_passes_api_key_and_base_url(self):
        from agentic_eval.core.llm.llm import LLM

        with (
            patch("agentic_eval.core.llm.llm.OpenAI") as mock_sync,
            patch("agentic_eval.core.llm.llm.AsyncOpenAI") as mock_async,
        ):
            LLM(
                provider="openai",
                model_name="custom-gpt",
                api_key={
                    "api_key": "sk-custom-test-key",
                    "api_base": "https://custom-endpoint.example.test/v1",
                },
            )
            mock_sync.assert_called_once_with(
                api_key="sk-custom-test-key",
                base_url="https://custom-endpoint.example.test/v1",
            )
            mock_async.assert_called_once_with(
                api_key="sk-custom-test-key",
                base_url="https://custom-endpoint.example.test/v1",
            )


@pytest.mark.django_db
class TestPromptBaseTemplateNormalization:
    def test_serializer_normalizes_string_message_content_to_text_part_list(self):
        org = Organization.objects.create(name="Template Org")
        tpl = PromptBaseTemplate.objects.create(
            name="Sample Support",
            organization=org,
            is_sample=True,
            prompt_config_snapshot={
                "messages": [
                    {"role": "system", "content": "You are a helpful assistant."},
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "Already structured"}],
                    },
                ]
            },
        )
        data = PromptBaseTemplateSerializer(tpl).data
        msgs = data["prompt_config_snapshot"]["messages"]
        assert msgs[0]["content"] == [
            {"type": "text", "text": "You are a helpful assistant."}
        ]
        assert msgs[1]["content"] == [{"type": "text", "text": "Already structured"}]


@pytest.mark.django_db
class TestOrgSetupUpdatesBothNameAndDisplayName:
    def test_manage_team_post_sets_both_organization_name_and_display_name(
        self, organization, user
    ):
        from rest_framework.test import APIRequestFactory, force_authenticate

        from accounts.views.workspace_management import ManageTeamView

        organization.name = "initial-placeholder"
        organization.display_name = ""
        organization.is_new = True
        organization.save(update_fields=["name", "display_name", "is_new"])

        factory = APIRequestFactory()
        req = factory.post(
            "/accounts/manage-team/",
            {"org_name": "Acme Robotics"},
            format="json",
        )
        force_authenticate(req, user=user)
        req.organization = organization
        with patch(
            "accounts.views.workspace_management.mixpanel_tracker.update_org_details"
        ):
            resp = ManageTeamView.as_view()(req)

        assert resp.status_code in (200, 201), getattr(resp, "data", None)
        organization.refresh_from_db()
        assert organization.display_name == "Acme Robotics"
        assert organization.name == "Acme Robotics"
        assert organization.is_new is False
