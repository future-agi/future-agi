import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.run_prompt import PromptTemplate, PromptVersion, RunPrompter
from model_hub.views.develop_dataset import UpdateColumnNameView


def _assert_field_error(response, field_name):
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert field_name in response.json()["details"]


def _create_prompt_template(organization, workspace, user, name):
    template = PromptTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    version = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        output=[
            {
                "customer": {"name": "Ada", "tier": "enterprise"},
                "score": 98,
            }
        ],
        metadata={
            "derived_variables": {
                "answer": {
                    "paths": ["customer.name", "score"],
                    "schema": {
                        "customer.name": {"type": "string", "sample": "Ada"},
                        "score": {"type": "number", "sample": 98},
                    },
                    "full_variables": ["answer.customer.name", "answer.score"],
                    "raw_sample": {"customer": {"name": "Ada"}, "score": 98},
                    "is_json": True,
                },
                "plain_text": {
                    "paths": [],
                    "schema": {},
                    "full_variables": [],
                    "is_json": False,
                },
            }
        },
    )
    return template, version


@pytest.mark.django_db
class TestDerivedVariableContracts:
    def test_renaming_run_prompt_column_updates_prompt_version_metadata(
        self, organization, workspace, user
    ):
        dataset = Dataset.no_workspace_objects.create(
            name="Rename derived variables dataset",
            organization=organization,
            workspace=workspace,
            user=user,
        )
        template = PromptTemplate.no_workspace_objects.create(
            name="Rename derived variables template",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        version = PromptVersion.no_workspace_objects.create(
            original_template=template,
            template_version="v1",
            metadata={
                "derived_variables": {
                    "answer": {
                        "full_variables": ["answer.customer.name"],
                    }
                }
            },
        )
        run_prompter = RunPrompter.no_workspace_objects.create(
            dataset=dataset,
            name="Rename derived variables run prompt",
            model="test-model",
            organization=organization,
            workspace=workspace,
            messages=[{"role": "user", "content": "Return JSON"}],
            run_prompt_config={
                "prompt_template_id": str(template.id),
                "derived_variables": {"full_variables": ["answer.customer.name"]},
            },
        )
        column = Column.no_workspace_objects.create(
            dataset=dataset,
            name="answer",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
            source_id=str(run_prompter.id),
        )

        UpdateColumnNameView()._update_derived_variables_for_renamed_column(
            dataset, column, "answer", "response"
        )

        run_prompter.refresh_from_db()
        version.refresh_from_db()
        assert run_prompter.run_prompt_config["derived_variables"][
            "full_variables"
        ] == ["response.customer.name"]
        assert version.metadata["derived_variables"] == {
            "response": {"full_variables": ["response.customer.name"]}
        }

    def test_renaming_run_prompt_column_does_not_update_foreign_organization_version(
        self, organization, workspace, user
    ):
        dataset = Dataset.no_workspace_objects.create(
            name="Foreign organization dataset",
            organization=organization,
            workspace=workspace,
            user=user,
        )
        foreign_organization = Organization.objects.create(
            name="Foreign derived variables organization"
        )
        foreign_template, foreign_version = _create_prompt_template(
            foreign_organization,
            None,
            user,
            "Foreign organization prompt",
        )
        foreign_original_metadata = foreign_version.metadata.copy()
        run_prompter = RunPrompter.no_workspace_objects.create(
            dataset=dataset,
            name="Foreign organization run prompt",
            model="test-model",
            organization=organization,
            workspace=workspace,
            run_prompt_config={
                "prompt_template_id": str(foreign_template.id),
                "derived_variables": {
                    "answer": {"full_variables": ["answer.customer.name"]}
                },
            },
        )
        column = Column.no_workspace_objects.create(
            dataset=dataset,
            name="answer",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
            source_id=str(run_prompter.id),
        )

        UpdateColumnNameView()._update_derived_variables_for_renamed_column(
            dataset, column, "answer", "response"
        )

        foreign_version.refresh_from_db()
        assert foreign_version.metadata == foreign_original_metadata

    def test_renaming_run_prompt_column_does_not_update_foreign_workspace_version(
        self, organization, workspace, user
    ):
        dataset = Dataset.no_workspace_objects.create(
            name="Foreign workspace dataset",
            organization=organization,
            workspace=workspace,
            user=user,
        )
        foreign_workspace = Workspace.no_workspace_objects.create(
            name="Foreign derived variables workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        foreign_template, foreign_version = _create_prompt_template(
            organization,
            foreign_workspace,
            user,
            "Foreign workspace prompt",
        )
        foreign_original_metadata = foreign_version.metadata.copy()
        run_prompter = RunPrompter.no_workspace_objects.create(
            dataset=dataset,
            name="Foreign workspace run prompt",
            model="test-model",
            organization=organization,
            workspace=workspace,
            run_prompt_config={
                "prompt_template_id": str(foreign_template.id),
                "derived_variables": {
                    "answer": {"full_variables": ["answer.customer.name"]}
                },
            },
        )
        column = Column.no_workspace_objects.create(
            dataset=dataset,
            name="answer",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
            source_id=str(run_prompter.id),
        )

        UpdateColumnNameView()._update_derived_variables_for_renamed_column(
            dataset, column, "answer", "response"
        )

        foreign_version.refresh_from_db()
        assert foreign_version.metadata == foreign_original_metadata

    @pytest.mark.parametrize("is_json", [True, False], ids=["json", "plain-text"])
    def test_dataset_derived_variables_for_run_prompt_column(
        self, auth_client, organization, workspace, is_json
    ):
        dataset = Dataset.no_workspace_objects.create(
            name="Derived variables dataset",
            organization=organization,
            workspace=workspace,
        )
        expected_variables = {
            "paths": ["customer.name"],
            "full_variables": ["answer.customer.name"],
            "schema": {"customer.name": {"type": "string", "sample": "Ada"}},
        }
        run_prompter = RunPrompter.no_workspace_objects.create(
            dataset=dataset,
            name="Derived variables run prompt",
            model="test-model",
            organization=organization,
            workspace=workspace,
            run_prompt_config={
                "derived_variables": {**expected_variables, "is_json": is_json}
            },
        )
        column = Column.no_workspace_objects.create(
            dataset=dataset,
            name="answer",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
            source_id=run_prompter.id,
        )
        column.refresh_from_db()
        run_prompter.refresh_from_db()
        # Match the types read by the service's real ORM queries, not mocks.
        assert isinstance(column.source_id, str)
        assert isinstance(run_prompter.id, uuid.UUID)
        assert column.source_id == str(run_prompter.id)

        response = auth_client.get(
            f"/model-hub/datasets/{dataset.id}/derived-variables/"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"] == {
            "derived_variables": {"answer": expected_variables} if is_json else {}
        }

    def test_preview_extracts_nested_json_without_saving(self, auth_client):
        response = auth_client.post(
            "/model-hub/prompt-templates/derived-variables/preview/",
            {
                "content": {
                    "customer": {"name": "Ada", "active": True},
                    "score": 98,
                },
                "column_name": "preview",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "preview.customer.name" in result["full_variables"]
        assert result["schema"]["customer.active"]["type"] == "boolean"
        assert result["schema"]["score"]["type"] == "number"

    def test_prompt_derived_variable_routes_scope_prompt_versions_to_workspace(
        self, auth_client, organization, workspace, user
    ):
        active_template, active_version = _create_prompt_template(
            organization,
            workspace,
            user,
            "Derived variables active prompt",
        )
        other_workspace = Workspace.objects.create(
            name="Derived variables other workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_template, hidden_version = _create_prompt_template(
            organization,
            other_workspace,
            user,
            "Derived variables hidden prompt",
        )
        hidden_original_metadata = hidden_version.metadata

        list_response = auth_client.get(
            f"/model-hub/prompt-templates/{active_template.id}/derived-variables/",
            {"version": "v1", "column_name": "answer"},
        )
        assert list_response.status_code == status.HTTP_200_OK
        list_result = list_response.json()["result"]
        assert list_result["version"] == "v1"
        assert list_result["derived_variables"] == {
            "answer": ["answer.customer.name", "answer.score"]
        }

        schema_response = auth_client.get(
            f"/model-hub/prompt-templates/{active_template.id}/"
            "derived-variables/answer/schema/",
            {"version": "v1"},
        )
        assert schema_response.status_code == status.HTTP_200_OK
        schema_result = schema_response.json()["result"]
        assert schema_result["paths"] == ["customer.name", "score"]
        assert schema_result["schema"]["customer.name"]["sample"] == "Ada"

        extract_response = auth_client.post(
            f"/model-hub/prompt-templates/{active_template.id}/"
            "derived-variables/extract/",
            {
                "version": "v1",
                "column_name": "extracted",
                "output_index": 0,
                "response_format_type": "json_object",
            },
            format="json",
        )
        assert extract_response.status_code == status.HTTP_200_OK
        extract_result = extract_response.json()["result"]
        assert "extracted.customer.name" in extract_result["full_variables"]

        active_version.refresh_from_db()
        assert (
            active_version.metadata["derived_variables"]["extracted"]["schema"][
                "score"
            ]["type"]
            == "number"
        )

        hidden_list_response = auth_client.get(
            f"/model-hub/prompt-templates/{hidden_template.id}/derived-variables/"
        )
        assert hidden_list_response.status_code == status.HTTP_404_NOT_FOUND

        hidden_schema_response = auth_client.get(
            f"/model-hub/prompt-templates/{hidden_template.id}/"
            "derived-variables/answer/schema/"
        )
        assert hidden_schema_response.status_code == status.HTTP_404_NOT_FOUND

        hidden_extract_response = auth_client.post(
            f"/model-hub/prompt-templates/{hidden_template.id}/"
            "derived-variables/extract/",
            {
                "version": "v1",
                "column_name": "blocked",
                "output_index": 0,
                "response_format_type": "json_object",
            },
            format="json",
        )
        assert hidden_extract_response.status_code == status.HTTP_404_NOT_FOUND
        hidden_version.refresh_from_db()
        assert hidden_version.metadata == hidden_original_metadata

    def test_preview_rejects_unknown_request_fields(self, auth_client):
        response = auth_client.post(
            "/model-hub/prompt-templates/derived-variables/preview/",
            {
                "content": {"answer": "yes"},
                "column_name": "output",
                "columnName": "legacy camel alias",
            },
            format="json",
        )

        _assert_field_error(response, "columnName")

    def test_preview_rejects_missing_content(self, auth_client):
        response = auth_client.post(
            "/model-hub/prompt-templates/derived-variables/preview/",
            {"column_name": "output"},
            format="json",
        )

        _assert_field_error(response, "content")

    def test_extract_rejects_unknown_request_fields(self, auth_client):
        response = auth_client.post(
            f"/model-hub/prompt-templates/{uuid.uuid4()}/derived-variables/extract/",
            {
                "version": "1",
                "column_name": "output",
                "columnName": "legacy camel alias",
            },
            format="json",
        )

        _assert_field_error(response, "columnName")

    def test_extract_rejects_missing_version(self, auth_client):
        response = auth_client.post(
            f"/model-hub/prompt-templates/{uuid.uuid4()}/derived-variables/extract/",
            {"column_name": "output"},
            format="json",
        )

        _assert_field_error(response, "version")
