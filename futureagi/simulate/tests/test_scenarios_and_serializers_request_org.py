"""Tests for request-scoped organization resolution in scenarios and serializers."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import serializers
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from model_hub.models.choices import DataTypeChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.prompt_label import PromptLabel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.serializers.kb import KnowledgeBaseCreateSerializer
from model_hub.serializers.prompt_base_template import PromptBaseTemplateSerializer
from model_hub.serializers.prompt_label import PromptLabelSerializer
from model_hub.serializers.tts_voices import TTSVoiceSerializer
from simulate.models import AgentDefinition, Scenarios
from simulate.serializers.requests.scenarios import ScenarioCreateRequestSerializer
from simulate.views.scenarios import (
    AddScenarioColumnsView,
    AddScenarioRowsView,
    CreateScenarioView,
    DeleteScenarioView,
    EditScenarioPromptsView,
    EditScenarioView,
    ScenariosListView,
    _request_organization,
    _scenario_add_columns_serializer_context,
)


def _org(name: str):
    return SimpleNamespace(id=uuid.uuid4(), name=name)


def _request(organization, user_organization, workspace=None):
    user = SimpleNamespace(
        id=uuid.uuid4(),
        organization=user_organization,
        workspace=workspace,
        is_authenticated=True,
    )
    return SimpleNamespace(
        user=user,
        organization=organization,
        workspace=workspace,
        validated_query_data={},
        validated_data={},
    )


def _drf_request(
    method: str,
    *,
    organization,
    user_organization,
    data=None,
    workspace=None,
):
    factory = APIRequestFactory()
    django_req = getattr(factory, method)("/", data=data, format="json")
    drf_req = Request(django_req, parsers=[JSONParser()])
    drf_req._user = SimpleNamespace(
        id=uuid.uuid4(),
        organization=user_organization,
        workspace=workspace,
        is_authenticated=True,
    )
    drf_req.organization = organization
    drf_req.workspace = workspace
    return drf_req


class TestScenariosViewsRequestOrganization:
    def test_request_organization_ignores_stale_user_org_when_none(self):
        stale_org = _org("stale")
        req = _request(organization=None, user_organization=stale_org)

        assert _request_organization(req) is None

    def test_request_organization_returns_bound_org(self):
        active_org = _org("active")
        stale_org = _org("stale")
        req = _request(organization=active_org, user_organization=stale_org)

        assert _request_organization(req) is active_org

    def test_add_columns_context_skips_lookup_when_request_org_none(self):
        stale_org = _org("stale")
        req = _request(organization=None, user_organization=stale_org)

        with patch.object(Scenarios.objects, "filter") as mock_filter:
            ctx = _scenario_add_columns_serializer_context(req, uuid.uuid4())

        assert ctx["scenario"] is None
        mock_filter.assert_not_called()

    def test_add_columns_context_uses_request_org(self):
        active_org = _org("active")
        stale_org = _org("stale")
        req = _request(organization=active_org, user_organization=stale_org)
        scenario_id = uuid.uuid4()
        sentinel = object()
        qs = MagicMock()
        qs.select_related.return_value.first.return_value = sentinel

        with patch.object(Scenarios.objects, "filter", return_value=qs) as mock_filter:
            ctx = _scenario_add_columns_serializer_context(req, scenario_id)

        assert ctx["scenario"] is sentinel
        assert mock_filter.call_args.kwargs["organization"] is active_org

    def test_list_view_returns_not_found_when_request_org_none(self):
        stale_org = _org("stale")
        req = _drf_request("get", organization=None, user_organization=stale_org)

        response = ScenariosListView().get(req)

        assert response.status_code == 404

    def test_create_delete_edit_and_add_views_reject_none_request_org(self):
        stale_org = _org("stale")
        scenario_id = uuid.uuid4()

        create_req = _drf_request(
            "post",
            organization=None,
            user_organization=stale_org,
            data={
                "name": "s1",
                "kind": Scenarios.ScenarioTypes.GRAPH,
                "source_type": Scenarios.SourceTypes.AGENT_DEFINITION,
                "agent_definition_id": str(uuid.uuid4()),
                "graph": {"nodes": []},
            },
        )
        with patch.object(
            ScenarioCreateRequestSerializer,
            "validate_agent_definition_id",
            side_effect=lambda value: value,
        ):
            assert CreateScenarioView().post(create_req).status_code == 404

        delete_req = _drf_request(
            "delete", organization=None, user_organization=stale_org
        )
        assert DeleteScenarioView().delete(delete_req, scenario_id).status_code == 404

        edit_req = _drf_request(
            "put",
            organization=None,
            user_organization=stale_org,
            data={"name": "renamed"},
        )
        assert EditScenarioView().put(edit_req, scenario_id).status_code == 404

        prompts_req = _drf_request(
            "put",
            organization=None,
            user_organization=stale_org,
            data={"prompts": "hello"},
        )
        assert (
            EditScenarioPromptsView().put(prompts_req, scenario_id).status_code == 404
        )

        rows_req = _drf_request(
            "post",
            organization=None,
            user_organization=stale_org,
            data={"num_rows": 10},
        )
        assert AddScenarioRowsView().post(rows_req, scenario_id).status_code == 404

        cols_req = _drf_request(
            "post",
            organization=None,
            user_organization=stale_org,
            data={
                "columns": [
                    {
                        "name": "col_a",
                        "data_type": DataTypeChoices.TEXT.value,
                        "description": "desc",
                    }
                ]
            },
        )
        assert AddScenarioColumnsView().post(cols_req, scenario_id).status_code == 404


class TestScenarioCreateRequestSerializerOrganization:
    def test_validate_script_url_uses_request_org_only(self):
        stale_org = _org("stale")
        active_org = _org("active")
        req_none = _request(organization=None, user_organization=stale_org)
        req_active = _request(organization=active_org, user_organization=stale_org)

        with patch(
            "simulate.serializers.requests.scenarios.script_url_error",
            return_value=None,
        ) as mock_check:
            s_none = ScenarioCreateRequestSerializer(context={"request": req_none})
            s_none.validate_script_url("https://example.com/script.py")
            assert mock_check.call_args.args == (
                "https://example.com/script.py",
                None,
            )

            s_active = ScenarioCreateRequestSerializer(context={"request": req_active})
            s_active.validate_script_url("https://example.com/script.py")
            assert mock_check.call_args.args == (
                "https://example.com/script.py",
                active_org.id,
            )

    def test_validate_dataset_id_refuses_none_and_uses_active_org(self):
        stale_org = _org("stale")
        active_org = _org("active")
        dataset_id = uuid.uuid4()

        s_none = ScenarioCreateRequestSerializer(
            context={"request": _request(None, stale_org)}
        )
        with patch.object(Dataset.objects, "get") as mock_get:
            with pytest.raises(serializers.ValidationError):
                s_none.validate_dataset_id(dataset_id)
            mock_get.assert_not_called()

        s_active = ScenarioCreateRequestSerializer(
            context={"request": _request(active_org, stale_org)}
        )
        with patch.object(Dataset.objects, "get", return_value=object()) as mock_get:
            assert s_active.validate_dataset_id(dataset_id) == dataset_id
            assert mock_get.call_args.kwargs["organization"] is active_org

    def test_validate_agent_definition_id_refuses_none_and_uses_active_org(self):
        stale_org = _org("stale")
        active_org = _org("active")
        agent_id = uuid.uuid4()

        s_none = ScenarioCreateRequestSerializer(
            context={"request": _request(None, stale_org)}
        )
        with patch.object(AgentDefinition.objects, "get") as mock_get:
            with pytest.raises(serializers.ValidationError):
                s_none.validate_agent_definition_id(agent_id)
            mock_get.assert_not_called()

        s_active = ScenarioCreateRequestSerializer(
            context={"request": _request(active_org, stale_org)}
        )
        with patch.object(
            AgentDefinition.objects, "get", return_value=object()
        ) as mock_get:
            assert s_active.validate_agent_definition_id(agent_id) == agent_id
            assert mock_get.call_args.kwargs["organization"] is active_org

    def test_validate_prompt_template_and_version_refuse_none_and_use_active_org(self):
        stale_org = _org("stale")
        active_org = _org("active")
        template_id = uuid.uuid4()
        version_id = uuid.uuid4()

        s_none = ScenarioCreateRequestSerializer(
            context={"request": _request(None, stale_org)}
        )
        with patch.object(PromptTemplate.objects, "get") as mock_tpl_get:
            with pytest.raises(serializers.ValidationError):
                s_none.validate_prompt_template_id(template_id)
            mock_tpl_get.assert_not_called()

        with patch.object(PromptVersion.objects, "get") as mock_ver_get:
            with pytest.raises(serializers.ValidationError):
                s_none.validate_prompt_version_id(version_id)
            mock_ver_get.assert_not_called()

        s_active = ScenarioCreateRequestSerializer(
            context={"request": _request(active_org, stale_org)}
        )
        with patch.object(
            PromptTemplate.objects, "get", return_value=object()
        ) as mock_tpl_get:
            assert s_active.validate_prompt_template_id(template_id) == template_id
            assert mock_tpl_get.call_args.kwargs["organization"] is active_org

        with patch.object(
            PromptVersion.objects, "get", return_value=object()
        ) as mock_ver_get:
            assert s_active.validate_prompt_version_id(version_id) == version_id
            assert (
                mock_ver_get.call_args.kwargs["original_template__organization"]
                is active_org
            )


class TestModelHubSerializersRequestOrganization:
    def test_prompt_base_template_serializer_refuses_none_and_uses_active_org(self):
        stale_org = _org("stale")
        active_org = _org("active")
        version = SimpleNamespace(id=uuid.uuid4(), is_draft=False)

        s_none = PromptBaseTemplateSerializer(
            context={"request": _request(None, stale_org)}
        )
        with patch.object(PromptVersion.no_workspace_objects, "get") as mock_get:
            with pytest.raises(serializers.ValidationError):
                s_none.validate_prompt_version(version)
            mock_get.assert_not_called()

        s_active = PromptBaseTemplateSerializer(
            context={"request": _request(active_org, stale_org)}
        )
        with patch.object(
            PromptVersion.no_workspace_objects, "get", return_value=version
        ) as mock_get:
            assert s_active.validate_prompt_version(version) is version
            assert (
                mock_get.call_args.kwargs["original_template__organization"]
                is active_org
            )

    def test_prompt_label_serializer_skips_none_and_scopes_to_active_org(self):
        stale_org = _org("stale")
        active_org = _org("active")

        s_none = PromptLabelSerializer(context={"request": _request(None, stale_org)})
        with patch.object(PromptLabel.no_workspace_objects, "filter") as mock_filter:
            assert s_none.validate({"name": "prod"}) == {"name": "prod"}
            mock_filter.assert_not_called()

        s_active = PromptLabelSerializer(
            context={"request": _request(active_org, stale_org)}
        )
        qs = MagicMock()
        qs.exists.return_value = False
        with patch.object(
            PromptLabel.no_workspace_objects, "filter", return_value=qs
        ) as mock_filter:
            assert s_active.validate({"name": "prod"}) == {"name": "prod"}
            mock_filter.assert_called_once()

    def test_kb_create_serializer_refuses_none_and_uses_active_org(self):
        stale_org = _org("stale")
        active_org = _org("active")

        s_none = KnowledgeBaseCreateSerializer(
            context={"request": _request(None, stale_org)}
        )
        with pytest.raises(serializers.ValidationError):
            s_none.create({"name": "kb"})

        s_active = KnowledgeBaseCreateSerializer(
            context={"request": _request(active_org, stale_org)}
        )
        with patch(
            "rest_framework.serializers.ModelSerializer.create",
            side_effect=lambda data: data,
        ):
            created = s_active.create({"name": "kb"})
            assert created["organization"] is active_org

    def test_tts_voice_serializer_refuses_none_and_uses_active_org(self):
        stale_org = _org("stale")
        active_org = _org("active")

        s_none = TTSVoiceSerializer(context={"request": _request(None, stale_org)})
        with pytest.raises(serializers.ValidationError):
            s_none.create({"name": "voice"})

        s_active = TTSVoiceSerializer(
            context={"request": _request(active_org, stale_org)}
        )
        with patch(
            "rest_framework.serializers.ModelSerializer.create",
            side_effect=lambda data: data,
        ):
            created = s_active.create({"name": "voice"})
            assert created["organization"] is active_org
            assert created["voice_type"] == "custom"
