"""
API Tests for Dynamic Columns endpoints in dynamic_columns.py.

Endpoints covered:
- AddVectorDBColumnView: POST - Add a column from vector database queries
- ExtractJsonColumnView: POST - Extract JSON values from a column
- ClassifyColumnView: POST - Classify text content using LLM
- ExtractEntitiesView: POST - Extract entities from text using LLM
- AddApiColumnView: POST - Add a column by making API calls
- ExecutePythonCodeView: POST - Execute Python code on rows
- ConditionalColumnView: POST - Create conditional columns
- GetOperationConfigView: GET - Get operation configuration
- RerunOperationView: POST - Rerun an operation on a column
- PreviewDatasetOperationView: POST - Preview operations on sample rows
"""

import json
import logging
import time
import uuid
from concurrent.futures import Future
from unittest.mock import Mock, patch

import pytest
import requests
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from sentry_sdk.integrations.logging import LoggingIntegration

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.api_key import ApiKey, SecretModel
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.views import develop_dataset
from model_hub.views.dynamic_columns import (
    AddApiColumnView,
    ConditionalColumnView,
    ExecutePythonCodeView,
    ExtractEntitiesView,
    ExtractJsonColumnView,
    add_api_column_async,
    add_vector_db_column_async,
)
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context
from tfc.tests.sentry_capture import sentry_capture


@pytest.mark.django_db
class DynamicColumnsBaseTestCase(APITestCase):
    """Base test case for Dynamic Columns API tests."""

    organization: Organization
    workspace: Workspace

    @classmethod
    def setUpTestData(cls):
        """Set up test data for the entire test class."""
        cls.organization = Organization.objects.create(name="Test Organization")
        cls.other_organization = Organization.objects.create(name="Other Organization")

        cls.user = User.objects.create_user(
            email="test@example.com",
            password="testpassword123",
            name="Test User",
            organization=cls.organization,
            organization_role=OrganizationRoles.OWNER,
        )

        cls.other_user = User.objects.create_user(
            email="other@example.com",
            password="testpassword123",
            name="Other User",
            organization=cls.other_organization,
            organization_role=OrganizationRoles.OWNER,
        )

        # Create workspaces
        cls.workspace = Workspace.objects.create(
            name="Default Workspace",
            organization=cls.organization,
            is_default=True,
            created_by=cls.user,
        )
        cls.other_workspace = Workspace.objects.create(
            name="Default Workspace",
            organization=cls.other_organization,
            is_default=True,
            created_by=cls.other_user,
        )

    def setUp(self):
        """Set up for each test method."""
        # Set workspace context for signals
        set_workspace_context(workspace=self.workspace, organization=self.organization)
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        self.client.credentials(HTTP_X_WORKSPACE_ID=str(self.workspace.id))

        # Patch APIView.initial to inject workspace for all requests in this test class
        from rest_framework.views import APIView

        self.original_initial = APIView.initial
        workspace = self.workspace

        def initial_with_workspace(view_self, request, *args, **view_kwargs):
            # Inject workspace before view processing
            request.workspace = workspace
            return self.original_initial(view_self, request, *args, **view_kwargs)

        self.workspace_patcher = patch.object(
            APIView, "initial", initial_with_workspace
        )
        self.workspace_patcher.start()

    def tearDown(self):
        """Clean up after each test method."""
        self.workspace_patcher.stop()

    def create_test_dataset(
        self,
        name="Test Dataset",
        organization=None,
        user=None,
        source=DatasetSourceChoices.BUILD.value,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        num_columns=2,
        num_rows=3,
    ):
        """Helper method to create a test dataset with columns and rows."""
        org = organization or self.organization
        usr = user or self.user

        dataset = Dataset.objects.create(
            name=name,
            organization=org,
            user=usr,
            source=source,
            model_type=model_type,
            column_order=[],
            column_config={},
        )

        columns = []
        column_order = []
        column_config = {}

        for i in range(num_columns):
            column = Column.objects.create(
                name=f"Column {i + 1}",
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.OTHERS.value,
                dataset=dataset,
            )
            columns.append(column)
            column_order.append(str(column.id))
            column_config[str(column.id)] = {"is_visible": True, "is_frozen": None}

        dataset.column_order = column_order
        dataset.column_config = column_config
        dataset.save()

        rows = []
        for i in range(num_rows):
            row = Row.objects.create(dataset=dataset, order=i)
            rows.append(row)
            for j, column in enumerate(columns):
                Cell.objects.create(
                    row=row,
                    column=column,
                    dataset=dataset,
                    value=f"Row {i + 1}, Col {j + 1}",
                )

        return dataset, columns, rows

    def create_json_dataset(self):
        """Helper method to create a dataset with JSON data in cells."""
        dataset, columns, rows = self.create_test_dataset(num_columns=1, num_rows=3)
        column = columns[0]

        # Update cells with JSON data
        for i, row in enumerate(rows):
            cell = Cell.objects.get(row=row, column=column)
            cell.value = json.dumps(
                {"name": f"User{i}", "age": 20 + i, "nested": {"key": f"value{i}"}}
            )
            cell.save()

        return dataset, column, rows


# =============================================================================
# ExtractJsonColumnView Tests
# =============================================================================
@pytest.mark.django_db
class TestExtractJsonColumnView(DynamicColumnsBaseTestCase):
    """Tests for ExtractJsonColumnView."""

    def test_extract_json_bad_payload_variants(self):
        """All bad-payload paths for extract_json_column return 400.

        Uses ``subTest`` so each variant is reported independently on failure
        while sharing the dataset/columns setup once.
        """
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("extract_json_column", kwargs={"dataset_id": str(dataset.id)})
        column_id = str(columns[0].id)
        existing_name = columns[0].name

        variants = [
            (
                "missing_column_id",
                {"json_key": "name", "new_column_name": "Extracted Name"},
            ),
            (
                "missing_json_key",
                {"column_id": column_id, "new_column_name": "Extracted Name"},
            ),
            (
                "column_name_exists",
                {
                    "column_id": column_id,
                    "json_key": "name",
                    "new_column_name": existing_name,
                },
            ),
            (
                "invalid_concurrency_negative",
                {
                    "column_id": column_id,
                    "json_key": "name",
                    "new_column_name": "Extracted Name",
                    "concurrency": -1,
                },
            ),
            (
                "invalid_concurrency_string",
                {
                    "column_id": column_id,
                    "json_key": "name",
                    "new_column_name": "Extracted Name",
                    "concurrency": "invalid",
                },
            ),
        ]
        for name, payload in variants:
            with self.subTest(variant=name):
                response = self.client.post(url, data=payload, format="json")
                assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("model_hub.views.dynamic_columns.extract_json_async.delay")
    def test_extract_json_success(self, mock_task):
        """Test successful JSON extraction column creation."""
        dataset, column, _ = self.create_json_dataset()
        url = reverse("extract_json_column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(column.id),
                "json_key": "name",
                "new_column_name": "Extracted Name",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert "new_column_id" in response.json()["result"]
        mock_task.assert_called_once()

    @patch("model_hub.views.dynamic_columns.extract_json_async.delay")
    def test_extract_json_nested_key(self, mock_task):
        """Test JSON extraction with nested key using dot notation."""
        dataset, column, _ = self.create_json_dataset()
        url = reverse("extract_json_column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(column.id),
                "json_key": "nested.key",
                "new_column_name": "Nested Value",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert "new_column_id" in response.json()["result"]
        mock_task.assert_called_once()


# =============================================================================
# ClassifyColumnView Tests
# =============================================================================
@pytest.mark.django_db
class TestClassifyColumnView(DynamicColumnsBaseTestCase):
    """Tests for ClassifyColumnView."""

    def test_classify_missing_column_id(self):
        """Test that missing column_id returns bad request."""
        dataset, _, _ = self.create_test_dataset()
        url = reverse("classify-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "labels": ["positive", "negative"],
                "new_column_name": "Sentiment",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_classify_missing_labels(self):
        """Test that missing labels returns bad request."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("classify-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(columns[0].id),
                "new_column_name": "Sentiment",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_classify_labels_less_than_two(self):
        """Test that labels with less than 2 items returns bad request."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("classify-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(columns[0].id),
                "labels": ["positive"],  # Only one label
                "new_column_name": "Sentiment",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_classify_labels_not_list(self):
        """Test that labels not being a list returns bad request."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("classify-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(columns[0].id),
                "labels": "positive,negative",  # String instead of list
                "new_column_name": "Sentiment",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_classify_column_name_exists(self):
        """Test that duplicate column name returns bad request."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("classify-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(columns[0].id),
                "labels": ["positive", "negative"],
                "new_column_name": columns[0].name,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("model_hub.views.dynamic_columns.classify_column_async.delay")
    def test_classify_success(self, mock_task):
        """Test successful classification column creation."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("classify-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(columns[0].id),
                "labels": ["positive", "negative", "neutral"],
                "new_column_name": "Sentiment",
                "language_model_id": "gpt-4o",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert "new_column_id" in response.json()["result"]
        mock_task.assert_called_once()


# =============================================================================
# ExtractEntitiesView Tests
# =============================================================================
@pytest.mark.django_db
class TestExtractEntitiesView(DynamicColumnsBaseTestCase):
    """Tests for ExtractEntitiesView."""

    def test_extract_entities_missing_column_id(self):
        """Test that missing column_id returns bad request."""
        dataset, _, _ = self.create_test_dataset()
        url = reverse("extract-entities", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "instruction": "Extract person names",
                "new_column_name": "Entities",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_extract_entities_missing_instruction(self):
        """Test that missing instruction returns bad request."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("extract-entities", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(columns[0].id),
                "new_column_name": "Entities",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("model_hub.views.dynamic_columns.extract_async.delay")
    def test_extract_entities_success(self, mock_task):
        """Test successful entity extraction column creation."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("extract-entities", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(columns[0].id),
                "instruction": "Extract all person names mentioned in the text",
                "new_column_name": "Person Names",
                "language_model_id": "gpt-4",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert "new_column_id" in response.json()["result"]
        assert response.json()["result"]["new_column_name"] == "Person Names"
        mock_task.assert_called_once()

    def test_extract_entities_populates_cell_from_array_response(self):
        """A JSON-array LLM response yields a populated cell value, not None.

        Drives ExtractEntitiesView._extract_entities through the real
        ResponseFormatter (the live extract_async path). Red before the fix:
        the formatter returned the raw JSON string, so the isinstance(list)
        check failed and _extract_entities returned None -> every generated
        cell was empty.
        """
        from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
        from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.response_formatter import (  # noqa: E501
            ResponseFormatter,
        )

        _, columns, rows = self.create_test_dataset(num_columns=1, num_rows=1)
        # _extract_entities runs per-thread in production and calls
        # close_old_connections(); preload the relation chain so no lazy query
        # fires after the connection is recycled.
        cell = Cell.objects.select_related(
            "column__dataset__organization", "column__dataset__workspace"
        ).get(row=rows[0], column=columns[0])

        def run_real_formatter(run_prompt_self, *args, **kwargs):
            # The model emits a JSON array as text; let the REAL formatter parse
            # it exactly as the LLM handler does on the live path.
            mock_resp = Mock()
            mock_resp.choices = [Mock()]
            mock_resp.choices[0].message = Mock()
            mock_resp.choices[0].message.content = '["Paris", "France"]'
            mock_resp.choices[0].message.tool_calls = None
            mock_resp.usage = Mock(prompt_tokens=1, completion_tokens=1, total_tokens=2)
            mock_resp.model = "gpt-4o"
            return ResponseFormatter.format_llm_response(
                response=mock_resp,
                model=run_prompt_self.model,
                start_time=time.time(),
                output_format=run_prompt_self.output_format,
            )

        # _extract_entities calls close_old_connections() for per-thread
        # connection hygiene; in this single-thread test that would recycle the
        # shared test connection, so neutralize it (not what we're asserting).
        with (
            patch.object(RunPrompt, "litellm_response", run_real_formatter),
            patch("model_hub.views.dynamic_columns.close_old_connections"),
        ):
            value, value_infos = ExtractEntitiesView()._extract_entities(
                cell=cell,
                instruction="Extract the cities and countries",
                model="gpt-4o",
            )

        assert value == json.dumps(["Paris", "France"])
        assert value is not None
        assert not (value_infos and "reason" in value_infos)


# =============================================================================
# AddApiColumnView Tests
# =============================================================================
@pytest.mark.django_db
class TestAddApiColumnView(DynamicColumnsBaseTestCase):
    """Tests for AddApiColumnView."""

    def test_api_column_missing_column_name(self):
        """Test that missing column_name returns bad request."""
        dataset, _, _ = self.create_test_dataset()
        url = reverse("add-api-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "config": {
                    "url": "https://api.example.com/data",
                    "method": "GET",
                    "output_type": "string",
                }
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_api_column_missing_config(self):
        """Test that missing config returns bad request."""
        dataset, _, _ = self.create_test_dataset()
        url = reverse("add-api-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url, data={"column_name": "API Result"}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_api_column_incomplete_config(self):
        """Test that incomplete config returns bad request."""
        dataset, _, _ = self.create_test_dataset()
        url = reverse("add-api-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_name": "API Result",
                "config": {
                    "url": "https://api.example.com/data",
                    # Missing method and output_type
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("model_hub.views.dynamic_columns.add_api_column_async.delay")
    def test_api_column_success(self, mock_task):
        """Test successful API column creation."""
        dataset, _, _ = self.create_test_dataset()
        url = reverse("add-api-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_name": "API Result",
                "config": {
                    "url": "https://api.example.com/data",
                    "method": "GET",
                    "output_type": "string",
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert "new_column_id" in response.json()["result"]
        mock_task.assert_called_once()


# =============================================================================
# ExecutePythonCodeView Tests
# =============================================================================
@pytest.mark.django_db
class TestExecutePythonCodeView(DynamicColumnsBaseTestCase):
    """Tests for ExecutePythonCodeView."""

    @pytest.mark.skip(reason="API deprecated for security reasons")
    def test_execute_code_missing_code(self):
        """Test that missing code returns bad request."""
        dataset, _, _ = self.create_test_dataset()
        url = reverse("execute-python", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url, data={"new_column_name": "Code Result"}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.skip(reason="API deprecated for security reasons")
    def test_execute_code_column_name_exists(self):
        """Test that duplicate column name returns bad request."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("execute-python", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "code": "def main(**kwargs): return 'test'",
                "new_column_name": columns[0].name,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.skip(reason="API deprecated for security reasons")
    @patch("model_hub.views.dynamic_columns.execute_python_code_async.delay")
    def test_execute_code_success(self, mock_task):
        """Test successful Python code execution column creation."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("execute-python", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "code": """
def main(**kwargs):
    col1 = kwargs.get('Column 1', '')
    col2 = kwargs.get('Column 2', '')
    return f"{col1} - {col2}"
""",
                "new_column_name": "Combined",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert "new_column_id" in response.json()["result"]
        mock_task.assert_called_once()


# =============================================================================
# ExecutePythonCodeView Security Tests
# =============================================================================
@pytest.mark.django_db
class TestExecutePythonCodeViewSecurity(DynamicColumnsBaseTestCase):
    """Security tests for ExecutePythonCodeView."""

    def test_dangerous_constructs_blocked(self):
        """Dangerous Python constructs (imports, eval, exec, open) must be blocked.

        Uses ``subTest`` so each construct is reported independently on failure
        while sharing the (expensive) dataset setup once.
        """
        view = ExecutePythonCodeView()
        _, _, rows = self.create_test_dataset()

        dangerous = [
            ("import_os", "import os\ndef main(**kwargs): return os.getcwd()"),
            ("import_sys", "import sys\ndef main(**kwargs): return sys.path"),
            (
                "import_subprocess",
                "import subprocess\ndef main(**kwargs): return subprocess.run(['ls'])",
            ),
            ("eval_call", "def main(**kwargs): return eval('1+1')"),
            ("exec_call", "def main(**kwargs): exec('x=1'); return x"),
            ("open_call", "def main(**kwargs): return open('/etc/passwd').read()"),
        ]
        for name, code in dangerous:
            with self.subTest(construct=name):
                result, error_info = view._execute_python_code(rows[0], code)
                assert "Dangerous pattern" in result
                assert error_info is not None

    @pytest.mark.skip(reason="API deprecated for security reasons")
    def test_safe_code_with_os_in_string(self):
        """Test that strings containing 'os' are allowed (e.g., 'diagnosis')."""
        view = ExecutePythonCodeView()
        dataset, _, rows = self.create_test_dataset()

        result, error_info = view._execute_python_code(
            rows[0], "def main(**kwargs): return 'diagnosis complete'"
        )

        # This should succeed because 'diagnosis' contains 'os' but is not importing os
        assert result == "diagnosis complete"
        assert error_info is None

    def test_missing_main_function(self):
        """Test that missing main function returns error."""
        view = ExecutePythonCodeView()
        dataset, _, rows = self.create_test_dataset()

        result, error_info = view._execute_python_code(rows[0], "x = 1 + 1")

        assert "main" in result.lower()
        assert error_info is not None


# =============================================================================
# ConditionalColumnView Tests
# =============================================================================
@pytest.mark.django_db
class TestConditionalColumnView(DynamicColumnsBaseTestCase):
    """Tests for ConditionalColumnView."""

    def test_conditional_missing_config(self):
        """Test that missing config returns bad request."""
        dataset, _, _ = self.create_test_dataset()
        url = reverse("conditional-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url, data={"new_column_name": "Conditional Result"}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_conditional_missing_column_name(self):
        """Test that missing new_column_name returns bad request."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("conditional-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "config": [
                    {
                        "branch_type": "if",
                        "condition": "value > 5",
                        "branch_node_config": {
                            "type": "static_value",
                            "config": {"value": "high"},
                        },
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("model_hub.views.dynamic_columns.conditional_column_async.delay")
    def test_conditional_success(self, mock_task):
        """Test successful conditional column creation."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("conditional-column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "new_column_name": "Priority",
                "config": [
                    {
                        "branch_type": "if",
                        "condition": "value contains urgent",
                        "branch_node_config": {
                            "type": "static_value",
                            "config": {"value": "high"},
                        },
                    },
                    {
                        "branch_type": "else",
                        "condition": "",
                        "branch_node_config": {
                            "type": "static_value",
                            "config": {"value": "normal"},
                        },
                    },
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert "new_column_id" in response.json()["result"]
        mock_task.assert_called_once()


# =============================================================================
# GetOperationConfigView Tests
# =============================================================================
@pytest.mark.django_db
class TestGetOperationConfigView(DynamicColumnsBaseTestCase):
    """Tests for GetOperationConfigView."""

    def test_get_config_column_not_found(self):
        """Test that non-existent column returns bad request."""
        fake_column_id = str(uuid.uuid4())
        url = reverse("get-operation-config", kwargs={"column_id": fake_column_id})

        response = self.client.get(url)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_config_column_no_metadata(self):
        """Test that column without metadata returns bad request."""
        dataset, columns, _ = self.create_test_dataset()
        column = columns[0]
        column.metadata = None
        column.save()

        url = reverse("get-operation-config", kwargs={"column_id": str(column.id)})

        response = self.client.get(url)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_config_success(self):
        """Test successful retrieval of operation config."""
        dataset, columns, _ = self.create_test_dataset()
        column = columns[0]
        column.metadata = {"json_key": "name", "concurrency": 5}
        column.save()

        url = reverse("get-operation-config", kwargs={"column_id": str(column.id)})

        response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        # Check column_id is present
        assert "column_id" in result
        # Check metadata is present and non-empty
        assert "metadata" in result
        assert result["metadata"] is not None

    def test_get_config_other_organization(self):
        """Test that column from other organization is not accessible."""
        # Create dataset in other organization
        other_dataset = Dataset.objects.create(
            name="Other Dataset",
            organization=self.other_organization,
            user=self.other_user,
            source=DatasetSourceChoices.BUILD.value,
            model_type=ModelTypes.GENERATIVE_LLM.value,
        )
        other_column = Column.objects.create(
            name="Other Column",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
            dataset=other_dataset,
            metadata={"key": "value"},
        )

        url = reverse(
            "get-operation-config", kwargs={"column_id": str(other_column.id)}
        )

        response = self.client.get(url)

        # Should not find column due to organization filter
        assert response.status_code == status.HTTP_400_BAD_REQUEST


# =============================================================================
# RerunOperationView Tests
# =============================================================================
@pytest.mark.django_db
class TestRerunOperationView(DynamicColumnsBaseTestCase):
    """Tests for RerunOperationView."""

    def test_rerun_missing_operation_type(self):
        """Test that missing operation_type returns bad request."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("rerun-operation", kwargs={"column_id": str(columns[0].id)})

        response = self.client.post(url, data={"config": {}}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_rerun_invalid_operation_type_does_not_mutate_column_or_cells(self):
        """Test invalid operation_type rejects before rerun state mutation."""
        _, columns, _ = self.create_test_dataset()
        column = columns[0]
        column.metadata = {"key": "value"}
        column.status = StatusType.COMPLETED.value
        column.save(update_fields=["metadata", "status"])
        Cell.objects.filter(column=column).update(
            value="original",
            value_infos={"reason": "kept"},
            status=CellStatus.PASS.value,
        )

        url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})

        response = self.client.post(
            url, data={"operation_type": "invalid_type", "config": {}}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        column.refresh_from_db()
        assert column.status == StatusType.COMPLETED.value
        assert list(
            Cell.objects.filter(column=column)
            .order_by("row__order")
            .values_list("value", "value_infos", "status")
        ) == [
            ("original", {"reason": "kept"}, CellStatus.PASS.value),
            ("original", {"reason": "kept"}, CellStatus.PASS.value),
            ("original", {"reason": "kept"}, CellStatus.PASS.value),
        ]

    def _vector_rerun_column(self, model="owner/model"):
        _, columns, _ = self.create_test_dataset()
        column = columns[0]
        column.metadata = {
            "column_id": str(columns[1].id),
            "sub_type": "pinecone",
            "embedding_config": {"type": "huggingface", "model": model},
        }
        column.status = StatusType.COMPLETED.value
        column.save(update_fields=["metadata", "status"])
        Cell.objects.filter(column=column).update(
            value="original",
            value_infos={"reason": "kept"},
            status=CellStatus.PASS.value,
        )
        return column

    def _post_vector_rerun(self, column, **overrides):
        url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})
        return self.client.post(
            url, {"operation_type": "vector_db", **overrides}, format="json"
        )

    def _assert_refused_vector_rerun(self, column, mock_task, **overrides):
        original_metadata = column.metadata
        response = self._post_vector_rerun(column, **overrides)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert b"Hugging Face model id" in response.content
        column.refresh_from_db()
        assert column.metadata == original_metadata
        assert column.status == StatusType.COMPLETED.value
        assert (
            list(
                Cell.objects.filter(column=column).values_list(
                    "value", "value_infos", "status"
                )
            )
            == [("original", {"reason": "kept"}, CellStatus.PASS.value)] * 3
        )
        mock_task.assert_not_called()

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_rerun_vector_db_refuses_a_non_hub_model_override_without_changes(
        self, mock_task
    ):
        column = self._vector_rerun_column()
        for model in ("/srv/model", "../model", "https://example.invalid/m"):
            with self.subTest(model=model):
                self._assert_refused_vector_rerun(
                    column,
                    mock_task,
                    config={
                        "embedding_config": {"type": "huggingface", "model": model}
                    },
                )

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_rerun_vector_db_refuses_a_stored_non_hub_model(self, mock_task):
        self._assert_refused_vector_rerun(
            self._vector_rerun_column("/srv/model"), mock_task
        )

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_rerun_vector_db_refuses_a_non_dict_embedding_config(self, mock_task):
        self._assert_refused_vector_rerun(
            self._vector_rerun_column(),
            mock_task,
            config={"embedding_config": "owner/model"},
        )

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_rerun_vector_db_refuses_falsy_non_dict_embedding_config(self, mock_task):
        column = self._vector_rerun_column()
        for config in ([], "", 0, False):
            with self.subTest(embedding_config=config):
                self._assert_refused_vector_rerun(
                    column, mock_task, config={"embedding_config": config}
                )

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_rerun_vector_db_refuses_a_non_string_provider_type(self, mock_task):
        embedding_config = {"type": ["huggingface"], "model": "owner/model"}
        self._assert_refused_vector_rerun(
            self._vector_rerun_column(),
            mock_task,
            config={"embedding_config": embedding_config},
        )

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_rerun_vector_db_accepts_a_hub_model_override(self, mock_task):
        column = self._vector_rerun_column()
        embedding_config = {"type": "huggingface", "model": "BAAI/bge-small-en-v1.5"}
        response = self._post_vector_rerun(
            column, config={"embedding_config": embedding_config}
        )
        assert response.status_code == status.HTTP_200_OK
        mock_task.assert_called_once()
        column.refresh_from_db()
        assert column.metadata["embedding_config"] == embedding_config

    def test_rerun_invalid_override_does_not_mutate_metadata_or_cells(self):
        """Test invalid override config rejects before any rerun state mutation."""
        _, columns, _ = self.create_test_dataset()
        column = columns[0]
        original_metadata = {
            "column_id": str(columns[1].id),
            "json_key": "name",
            "concurrency": 5,
        }
        column.metadata = original_metadata
        column.status = StatusType.COMPLETED.value
        column.save(update_fields=["metadata", "status"])
        Cell.objects.filter(column=column).update(
            value="original",
            value_infos={"reason": "kept"},
            status=CellStatus.PASS.value,
        )

        url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})

        response = self.client.post(
            url,
            data={
                "operation_type": "extract_json",
                "config": {"json_key": ""},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        column.refresh_from_db()
        assert column.metadata == original_metadata
        assert column.status == StatusType.COMPLETED.value
        assert list(
            Cell.objects.filter(column=column)
            .order_by("row__order")
            .values_list("value", "value_infos", "status")
        ) == [
            ("original", {"reason": "kept"}, CellStatus.PASS.value),
            ("original", {"reason": "kept"}, CellStatus.PASS.value),
            ("original", {"reason": "kept"}, CellStatus.PASS.value),
        ]

    @patch("model_hub.views.dynamic_columns.classify_column_async.delay")
    def test_rerun_uses_stored_metadata_when_config_is_omitted(self, mock_task):
        """Test rerun uses stored operation config when no override is sent."""
        dataset, columns, _ = self.create_test_dataset()
        column = columns[0]
        labels = ["positive", "negative"]
        column.metadata = {
            "labels": labels,
            "language_model_id": "gpt-4o",
            "column_id": str(columns[1].id),
            "concurrency": 7,
        }
        column.status = StatusType.COMPLETED.value
        column.save(update_fields=["metadata", "status"])

        url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})

        response = self.client.post(
            url, data={"operation_type": "classify"}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        mock_task.assert_called_once_with(
            str(columns[1].id),
            labels,
            "gpt-4o",
            7,
            dataset.id,
            str(column.id),
            True,
        )

    @patch("model_hub.views.dynamic_columns.add_api_column_async.delay")
    def test_rerun_api_call_uses_flat_stored_metadata(self, mock_task):
        """Test API-call rerun accepts metadata shape created by add-api-column."""
        dataset, columns, _ = self.create_test_dataset()
        column = columns[0]
        column.metadata = {
            "url": "https://example.com/data",
            "method": "GET",
            "output_type": "string",
            "params": {"q": "status"},
            "headers": {},
            "body": {},
            "concurrency": 3,
        }
        column.save(update_fields=["metadata"])

        url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})

        response = self.client.post(
            url, data={"operation_type": "api_call"}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        mock_task.assert_called_once_with(
            {
                "url": "https://example.com/data",
                "method": "GET",
                "output_type": "string",
                "params": {"q": "status"},
                "headers": {},
                "body": {},
            },
            dataset.id,
            3,
            str(column.id),
            True,
        )

    @patch("model_hub.views.dynamic_columns.classify_column_async.delay")
    def test_rerun_classification_success(self, mock_task):
        """Test successful rerun of classification operation."""
        dataset, columns, rows = self.create_test_dataset()
        column = columns[0]
        column.metadata = {
            "labels": ["positive", "negative"],
            "language_model_id": "gpt-4o",
            "column_id": str(columns[1].id),
            "concurrency": 5,
        }
        column.save()

        # Create cells for the column
        for row in rows:
            Cell.objects.create(row=row, column=column, dataset=dataset, value="test")

        url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})

        response = self.client.post(
            url,
            data={
                "operation_type": "classify",
                "config": {
                    "labels": ["positive", "negative"],
                    "language_model_id": "gpt-4o",
                    "column_id": str(columns[1].id),
                    "concurrency": 5,
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        mock_task.assert_called_once()


# =============================================================================
# PreviewDatasetOperationView Tests
# =============================================================================
@pytest.mark.django_db
class TestPreviewDatasetOperationView(DynamicColumnsBaseTestCase):
    """Tests for PreviewDatasetOperationView."""

    @patch("model_hub.views.dynamic_columns.close_old_connections")
    def test_preview_invalid_operation_type(self, mock_close_conn):
        """Test that invalid operation type returns bad request."""
        dataset, _, _ = self.create_test_dataset()
        url = reverse(
            "preview-dataset-operation",
            kwargs={"dataset_id": str(dataset.id), "operation_type": "invalid"},
        )

        response = self.client.post(url, data={}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("model_hub.views.dynamic_columns.close_old_connections")
    def test_preview_extract_json(self, mock_close_conn):
        """Test preview of JSON extraction."""
        dataset, column, rows = self.create_json_dataset()
        url = reverse(
            "preview-dataset-operation",
            kwargs={"dataset_id": str(dataset.id), "operation_type": "extract_json"},
        )

        response = self.client.post(
            url,
            data={"column_id": str(column.id), "json_key": "name"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert "preview_results" in data
        assert len(data["preview_results"]) <= 3  # Sample size


# =============================================================================
# ExtractJsonColumnView Helper Method Tests
# =============================================================================
@pytest.mark.django_db
class TestExtractJsonColumnViewHelpers(DynamicColumnsBaseTestCase):
    """Tests for ExtractJsonColumnView helper methods."""

    @patch("model_hub.views.dynamic_columns.close_old_connections")
    def test_process_cell_valid_json(self, mock_close_conn):
        """Test _process_cell with valid JSON."""
        view = ExtractJsonColumnView()
        dataset, column, rows = self.create_json_dataset()
        cell = Cell.objects.get(row=rows[0], column=column)

        result = view._process_cell(cell, "name")

        assert result == "User0"

    @patch("model_hub.views.dynamic_columns.close_old_connections")
    def test_process_cell_nested_json(self, mock_close_conn):
        """Test _process_cell with nested JSON key."""
        view = ExtractJsonColumnView()
        dataset, column, rows = self.create_json_dataset()
        cell = Cell.objects.get(row=rows[0], column=column)

        result = view._process_cell(cell, "nested.key")

        assert result == "value0"

    @patch("model_hub.views.dynamic_columns.close_old_connections")
    def test_process_cell_missing_key(self, mock_close_conn):
        """Test _process_cell with missing JSON key raises KeyError."""
        view = ExtractJsonColumnView()
        dataset, column, rows = self.create_json_dataset()
        cell = Cell.objects.get(row=rows[0], column=column)

        with pytest.raises(KeyError) as exc_info:
            view._process_cell(cell, "nonexistent")

        assert "nonexistent" in str(exc_info.value)

    @patch("model_hub.views.dynamic_columns.close_old_connections")
    def test_process_cell_empty_value(self, mock_close_conn):
        """Test _process_cell with empty cell value."""
        view = ExtractJsonColumnView()
        dataset, column, rows = self.create_json_dataset()
        cell = Cell.objects.get(row=rows[0], column=column)
        cell.value = None
        cell.save()

        result = view._process_cell(cell, "name")

        assert result is None

    @patch("model_hub.views.dynamic_columns.close_old_connections")
    def test_process_cell_invalid_json(self, mock_close_conn):
        """Test _process_cell with invalid JSON raises ValueError."""
        view = ExtractJsonColumnView()
        dataset, column, rows = self.create_json_dataset()
        cell = Cell.objects.get(row=rows[0], column=column)
        cell.value = "not valid json"
        cell.save()

        with pytest.raises(ValueError) as exc_info:
            view._process_cell(cell, "name")

        assert "Invalid data format" in str(exc_info.value)


# =============================================================================
# AddApiColumnView Helper Method Tests
# =============================================================================
@pytest.mark.django_db
class TestAddApiColumnViewHelpers(DynamicColumnsBaseTestCase):
    """Tests for AddApiColumnView helper methods."""

    def test_replace_variables_no_placeholders(self):
        """Test _replace_variables with no placeholders."""
        view = AddApiColumnView()
        dataset, columns, rows = self.create_test_dataset()

        result = view._replace_variables("plain text", rows[0])

        assert result == "plain text"

    def test_replace_variables_with_placeholder(self):
        """Test _replace_variables with column placeholder."""
        view = AddApiColumnView()
        dataset, columns, rows = self.create_test_dataset()
        cell = Cell.objects.get(row=rows[0], column=columns[0])

        result = view._replace_variables(f"{{{{{columns[0].id}}}}}", rows[0])

        assert result == cell.value

    def test_replace_variables_with_dot_notation(self):
        """Test _replace_variables resolves nested JSON paths."""
        view = AddApiColumnView()
        dataset, column, rows = self.create_json_dataset()

        result = view._replace_variables(f"{{{{{column.id}.name}}}}", rows[0])
        assert result == "User0"

        result = view._replace_variables(f"{{{{{column.id}.nested.key}}}}", rows[0])
        assert result == "value0"

    def test_replace_variables_with_missing_path(self):
        """Test _replace_variables returns empty string for missing JSON path."""
        view = AddApiColumnView()
        dataset, column, rows = self.create_json_dataset()

        result = view._replace_variables(f"{{{{{column.id}.nonexistent}}}}", rows[0])
        assert result == ""

    def test_resolve_cell_value_plain_uuid(self):
        """Test _resolve_cell_value with a plain column UUID (no path)."""
        dataset, columns, rows = self.create_test_dataset()
        cell = Cell.objects.get(row=rows[0], column=columns[0])

        result = AddApiColumnView._resolve_cell_value(str(columns[0].id), rows[0])
        assert result == cell.value

    def test_resolve_cell_value_with_json_path(self):
        """Test _resolve_cell_value with UUID.dotted.path."""
        dataset, column, rows = self.create_json_dataset()

        result = AddApiColumnView._resolve_cell_value(f"{column.id}.age", rows[0])
        assert result == "20"

    def test_resolve_cell_value_nested_path(self):
        """Test _resolve_cell_value with deeply nested path."""
        dataset, column, rows = self.create_json_dataset()

        result = AddApiColumnView._resolve_cell_value(
            f"{column.id}.nested.key", rows[1]
        )
        assert result == "value1"

    def test_replace_variables_multiple_in_string(self):
        """Test _replace_variables with multiple variables in one string."""
        view = AddApiColumnView()
        dataset, column, rows = self.create_json_dataset()

        template = f"name={{{{{column.id}.name}}}}&age={{{{{column.id}.age}}}}"
        result = view._replace_variables(template, rows[0])
        assert result == "name=User0&age=20"


# =============================================================================
# AddApiColumnView call failures
# =============================================================================
SECRET_VALUE = "sk-test-SECRET-VALUE"
API_HOST = "api.example.test"
API_URL = f"https://{API_HOST}/v1"
LEAKY_URL = f"{API_URL}?api_key={SECRET_VALUE}"
DC_REQUEST = "model_hub.views.dynamic_columns.requests.request"
DD_REQUEST = "model_hub.views.develop_dataset.requests.request"
SECRET_MESSAGE = (
    "A secret used by this column is missing or not accessible. "
    "Update the column configuration."
)
SECRET_FAILURE = (
    SECRET_MESSAGE,
    {"reason": SECRET_MESSAGE, "error_code": "secret_unavailable"},
)
UNEXPECTED_MESSAGE = "Unexpected error while calling the API."


def _api_config(*, params=None, headers=None, output_type="string"):
    return {
        "url": API_URL,
        "method": "GET",
        "output_type": output_type,
        "params": params or {},
        "headers": headers or {},
    }


def _missing_secret_config():
    return _api_config(
        headers={"Authorization": {"type": "Secret", "value": str(uuid.uuid4())}}
    )


def _leaky_params():
    """A resolved secret travels in the query string, so error text can hold it."""
    return {"api_key": {"type": "PlainText", "value": SECRET_VALUE}}


def _ok_response(text="ok"):
    response = Mock(status_code=200, text=text)
    response.raise_for_status.return_value = None
    return response


def _http_error_response(status_code):
    upstream = requests.Response()
    upstream.status_code = status_code
    response = Mock(status_code=status_code, text="upstream failure")
    response.raise_for_status.side_effect = requests.exceptions.HTTPError(
        f"{status_code} Server Error for url: {LEAKY_URL}", response=upstream
    )
    return response


def _invalid_json_response():
    response = _ok_response(f"<html>{SECRET_VALUE}</html>")
    response.json.side_effect = requests.exceptions.JSONDecodeError(
        "Expecting value", response.text, 0
    )
    return response


def _leaky_error(error_type):
    return error_type(f"{error_type.__name__} for url: {LEAKY_URL}")


def _submit_inline(fn, *args):
    future: Future[object] = Future()
    future.set_result(fn(*args))
    return future


def _run_api_worker(module, activity, *args, **kwargs):
    with patch(f"model_hub.views.{module}.ThreadPoolExecutor") as pool:
        pool.return_value.__enter__.return_value.submit.side_effect = _submit_inline
        activity._original_func(*args, **kwargs)


def _running_cells(dataset, column, rows):
    for row in rows:
        Cell.objects.create(
            dataset=dataset,
            column=column,
            row=row,
            value=None,
            value_infos=json.dumps({}),
            status=CellStatus.RUNNING.value,
        )


def _assert_handled_quietly(caplog, sentry_transport, error_code, count=1):
    """Each failure is one warning; nothing reaches Sentry or leaks."""
    failures = [
        record
        for record in caplog.records
        if "api_column_call_failed" in record.getMessage()
    ]
    assert [record.levelno for record in failures] == [logging.WARNING] * count
    assert all(error_code in record.getMessage() for record in failures)
    # structlog's format_exc_info moves exc_info into an "exception" key of
    # the event dict, which reaches the stdlib record as record.msg.
    assert all(
        isinstance(record.msg, dict)
        and "exception" not in record.msg
        and "exc_info" not in record.msg
        for record in failures
    )
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert sentry_transport.events == []
    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert SECRET_VALUE not in log_text
    assert API_HOST not in log_text


@pytest.fixture
def sentry_transport():
    with sentry_capture(
        LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)
    ) as transport:
        yield transport


REQUEST_FAILURES = [
    pytest.param(
        lambda: _http_error_response(500),
        "http_error",
        "The API returned HTTP 500.",
        id="http_error",
    ),
    pytest.param(
        lambda: _leaky_error(requests.exceptions.ConnectionError),
        "connection_error",
        "Could not connect to the API host.",
        id="connection_error",
    ),
    pytest.param(
        lambda: _leaky_error(requests.exceptions.ConnectTimeout),
        "timeout",
        "The API did not respond in time.",
        id="connect_timeout",
    ),
    pytest.param(
        lambda: _leaky_error(requests.exceptions.ReadTimeout),
        "timeout",
        "The API did not respond in time.",
        id="read_timeout",
    ),
    pytest.param(
        lambda: _leaky_error(requests.exceptions.SSLError),
        "tls_error",
        "Could not establish a secure (TLS) connection to the API host.",
        id="ssl_error",
    ),
    pytest.param(
        lambda: _leaky_error(requests.exceptions.InvalidURL),
        "request_invalid",
        "The API request could not be sent (InvalidURL).",
        id="invalid_url",
    ),
    pytest.param(
        _invalid_json_response,
        "invalid_json",
        "The API response was not valid JSON.",
        id="invalid_json",
    ),
]


@pytest.mark.django_db
class TestAddApiColumnCallFailures:
    """API-column call failures become per-cell errors with safe reasons."""

    @pytest.fixture(autouse=True)
    def _capture_info_logs(self, caplog):
        caplog.set_level(logging.INFO)

    @pytest.fixture
    def api_dataset(self, organization, workspace, user):
        dataset = Dataset.objects.create(
            name="API Dataset",
            organization=organization,
            workspace=workspace,
            user=user,
            source=DatasetSourceChoices.BUILD.value,
            model_type=ModelTypes.GENERATIVE_LLM.value,
            column_order=[],
            column_config={},
        )
        rows = [Row.objects.create(dataset=dataset, order=i) for i in range(3)]
        column = Column.objects.create(
            name="API Result",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.API_CALL.value,
            dataset=dataset,
        )
        return dataset, column, rows

    def test_missing_secret_header_fails_cell_without_request(
        self, caplog, sentry_transport
    ):
        with patch(DC_REQUEST) as request_mock:
            result = AddApiColumnView()._make_api_call(None, _missing_secret_config())

        request_mock.assert_not_called()
        assert result == SECRET_FAILURE
        _assert_handled_quietly(caplog, sentry_transport, "secret_unavailable")

    def test_malformed_secret_id_matches_missing_message(
        self, caplog, sentry_transport
    ):
        config = _api_config(
            headers={"Authorization": {"type": "Secret", "value": "not-a-uuid"}}
        )

        with patch(DC_REQUEST) as request_mock:
            result = AddApiColumnView()._make_api_call(None, config)

        request_mock.assert_not_called()
        assert result == SECRET_FAILURE
        _assert_handled_quietly(caplog, sentry_transport, "secret_unavailable")

    def test_deleted_secret_param_matches_missing_message(
        self, organization, workspace, caplog, sentry_transport
    ):
        secret = SecretModel.objects.create(
            name="Deleted API key",
            key=SECRET_VALUE,
            organization=organization,
            workspace=workspace,
        )
        secret.delete()
        config = _api_config(
            params={"api_key": {"type": "Secret", "value": str(secret.id)}}
        )

        with patch(DC_REQUEST) as request_mock:
            result = AddApiColumnView()._make_api_call(None, config)

        request_mock.assert_not_called()
        assert result == SECRET_FAILURE
        assert SECRET_VALUE not in json.dumps(result)
        _assert_handled_quietly(caplog, sentry_transport, "secret_unavailable")

    @pytest.mark.parametrize(
        ("make_outcome", "error_code", "message"), REQUEST_FAILURES
    )
    def test_request_failures_are_handled_cell_errors(
        self, make_outcome, error_code, message, caplog, sentry_transport
    ):
        outcome = make_outcome()
        config = _api_config(params=_leaky_params(), output_type="object")

        with patch(DC_REQUEST) as request_mock:
            if isinstance(outcome, BaseException):
                request_mock.side_effect = outcome
            else:
                request_mock.return_value = outcome
            result = AddApiColumnView()._make_api_call(None, config)

        request_mock.assert_called_once()
        assert request_mock.call_args.kwargs["params"] == {"api_key": SECRET_VALUE}
        expected_infos = {"reason": message, "error_code": error_code}
        if error_code == "http_error":
            expected_infos["response_status"] = 500
        assert result == (message, expected_infos)
        assert SECRET_VALUE not in json.dumps(result)
        assert API_HOST not in json.dumps(result)
        _assert_handled_quietly(caplog, sentry_transport, error_code)

    def test_unexpected_exception_still_reaches_sentry(self, caplog, sentry_transport):
        with patch(DC_REQUEST, side_effect=RuntimeError("synthetic failure")):
            result = AddApiColumnView()._make_api_call(None, _api_config())

        assert result == (
            UNEXPECTED_MESSAGE,
            {"reason": UNEXPECTED_MESSAGE, "error_code": "unexpected"},
        )
        assert len(sentry_transport.events) == 1
        assert sentry_transport.events[0]["level"] == "error"
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert "api_column_call_unexpected_error" in errors[0].getMessage()

    def test_worker_create_marks_failed_cells_error_and_column_failed(
        self, api_dataset, caplog, sentry_transport
    ):
        dataset, column, rows = api_dataset

        with patch(DC_REQUEST) as request_mock:
            _run_api_worker(
                "dynamic_columns",
                add_api_column_async,
                _missing_secret_config(),
                dataset.id,
                1,
                column.id,
                is_rerun=False,
            )

        request_mock.assert_not_called()
        cells = list(Cell.objects.filter(column=column))
        assert len(cells) == len(rows)
        for cell in cells:
            assert cell.status == CellStatus.ERROR.value
            assert cell.value is None
            assert json.loads(cell.value_infos) == SECRET_FAILURE[1]
        column.refresh_from_db()
        assert column.status == StatusType.FAILED.value
        _assert_handled_quietly(
            caplog, sentry_transport, "secret_unavailable", count=len(rows)
        )

    def test_worker_rerun_partial_failure(self, api_dataset, caplog, sentry_transport):
        dataset, column, rows = api_dataset
        # The last row has no cell yet, as for a row added after the first run.
        _running_cells(dataset, column, rows[:2])
        outcomes = [
            _ok_response("first"),
            _leaky_error(requests.exceptions.ConnectionError),
            _ok_response("third"),
        ]

        with patch(DC_REQUEST, side_effect=outcomes):
            _run_api_worker(
                "dynamic_columns",
                add_api_column_async,
                _api_config(params=_leaky_params()),
                dataset.id,
                1,
                column.id,
                is_rerun=True,
            )

        cells = {cell.row_id: cell for cell in Cell.objects.filter(column=column)}
        assert set(cells) == {row.id for row in rows}
        assert [cells[row.id].status for row in rows] == [
            CellStatus.PASS.value,
            CellStatus.ERROR.value,
            CellStatus.PASS.value,
        ]
        assert [cells[row.id].value for row in rows] == ["first", None, "third"]
        assert json.loads(cells[rows[1].id].value_infos) == {
            "reason": "Could not connect to the API host.",
            "error_code": "connection_error",
        }
        assert all(SECRET_VALUE not in str(cell.value_infos) for cell in cells.values())
        column.refresh_from_db()
        assert column.status == StatusType.PARTIAL_COMPLETED.value
        _assert_handled_quietly(caplog, sentry_transport, "connection_error")

    @pytest.mark.parametrize("is_rerun", [False, True], ids=["create", "rerun"])
    def test_worker_success_unchanged(self, api_dataset, is_rerun, sentry_transport):
        dataset, column, rows = api_dataset
        if is_rerun:
            _running_cells(dataset, column, rows)

        with patch(DC_REQUEST, return_value=_ok_response("ok")):
            _run_api_worker(
                "dynamic_columns",
                add_api_column_async,
                _api_config(),
                dataset.id,
                1,
                column.id,
                is_rerun=is_rerun,
            )

        cells = list(Cell.objects.filter(column=column))
        assert len(cells) == len(rows)
        for cell in cells:
            assert cell.status == CellStatus.PASS.value
            assert cell.value == "ok"
            assert json.loads(cell.value_infos) == {"response_status": 200}
        column.refresh_from_db()
        assert column.status == StatusType.COMPLETED.value
        assert sentry_transport.events == []

    def test_preview_api_call_missing_secret(
        self, auth_client, api_dataset, sentry_transport
    ):
        dataset, _, rows = api_dataset
        url = reverse(
            "preview-dataset-operation",
            kwargs={"dataset_id": dataset.id, "operation_type": "api_call"},
        )

        with patch(DC_REQUEST) as request_mock:
            response = auth_client.post(
                url, {"config": _missing_secret_config()}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK
        results = response.json()["result"]["preview_results"]
        assert len(results) == len(rows)
        assert [json.loads(item["output"]) for item in results] == [
            list(SECRET_FAILURE)
        ] * len(rows)
        request_mock.assert_not_called()
        assert sentry_transport.events == []

    def test_conditional_api_branch_failure_is_error(self, api_dataset, organization):
        _, _, rows = api_dataset
        branches = [
            {
                "branch_type": "else",
                "condition": "",
                "branch_node_config": {
                    "type": "api_call",
                    "config": {"config": _missing_secret_config()},
                },
            }
        ]

        with patch(DC_REQUEST) as request_mock:
            value, value_infos = ConditionalColumnView()._process_row(
                rows[0], branches, org_id=organization.id
            )

        request_mock.assert_not_called()
        # The conditional worker stores a result with a "reason" as an ERROR
        # cell; a None value would instead read as "no branch matched".
        assert value == SECRET_MESSAGE
        assert value_infos == SECRET_FAILURE[1]

    def test_legacy_make_api_call_sanitizes_http_error(self, caplog, sentry_transport):
        config = _api_config(params=_leaky_params())

        with patch(DD_REQUEST, return_value=_http_error_response(502)) as request_mock:
            result = develop_dataset.AddApiColumnView()._make_api_call(None, config)

        request_mock.assert_called_once()
        message = "The API returned HTTP 502."
        assert result == (
            message,
            {"reason": message, "error_code": "http_error", "response_status": 502},
        )
        assert SECRET_VALUE not in json.dumps(result)
        assert API_HOST not in json.dumps(result)
        _assert_handled_quietly(caplog, sentry_transport, "http_error")

    def test_legacy_worker_marks_failed_cells_error_and_column_failed(
        self, api_dataset, caplog, sentry_transport
    ):
        dataset, column, rows = api_dataset

        with patch(DD_REQUEST) as request_mock:
            _run_api_worker(
                "develop_dataset",
                develop_dataset.add_api_column_async,
                _missing_secret_config(),
                dataset.id,
                1,
                column.id,
            )

        request_mock.assert_not_called()
        cells = list(Cell.objects.filter(column=column))
        assert len(cells) == len(rows)
        for cell in cells:
            assert cell.status == CellStatus.ERROR.value
            assert cell.value is None
            assert json.loads(cell.value_infos) == SECRET_FAILURE[1]
        column.refresh_from_db()
        assert column.status == StatusType.FAILED.value
        _assert_handled_quietly(
            caplog, sentry_transport, "secret_unavailable", count=len(rows)
        )


# =============================================================================
# AddVectorDBColumnView Tests
# =============================================================================
@pytest.mark.django_db
class TestAddVectorDBColumnView(DynamicColumnsBaseTestCase):
    """Tests for AddVectorDBColumnView."""

    def test_vector_db_missing_column_id(self):
        """Test that missing column_id returns bad request."""
        dataset, _, _ = self.create_test_dataset()
        url = reverse("add_vector_db_column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "new_column_name": "Vector Result",
                "sub_type": "pinecone",
                "api_key": str(uuid.uuid4()),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_vector_db_missing_sub_type(self):
        """Test that missing sub_type returns bad request."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("add_vector_db_column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(columns[0].id),
                "new_column_name": "Vector Result",
                "api_key": str(uuid.uuid4()),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_vector_db_missing_api_key(self):
        """Test that missing api_key returns bad request."""
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("add_vector_db_column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(columns[0].id),
                "new_column_name": "Vector Result",
                "sub_type": "pinecone",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_vector_db_success(self, mock_task):
        """Test successful vector DB column creation."""
        dataset, columns, _ = self.create_test_dataset()

        # Create a secret for API key
        secret = SecretModel.objects.create(
            name="Test Pinecone Key",
            key="test-pinecone-api-key",  # key is encrypted on save
            organization=self.organization,
        )

        url = reverse("add_vector_db_column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(columns[0].id),
                "new_column_name": "Vector Result",
                "sub_type": "pinecone",
                "api_key": str(secret.id),
                "index_name": "test-index",
                "top_k": 5,
                "embedding_config": {
                    "type": "openai",
                    "model": "text-embedding-3-small",
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert "new_column_id" in response.json()["result"]
        mock_task.assert_called_once()

    @patch("agentic_eval.core.embeddings.serving_client._probe", return_value=False)
    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_vector_db_refused_without_model_serving(self, mock_task, _probe):
        """Every embedding type goes through model serving, so without it the
        column could only fill with errors: refused up front with the reason."""
        dataset, columns, _ = self.create_test_dataset()
        secret = SecretModel.objects.create(
            name="Test Pinecone Key",
            key="test-pinecone-api-key",
            organization=self.organization,
        )
        url = reverse("add_vector_db_column", kwargs={"dataset_id": str(dataset.id)})

        response = self.client.post(
            url,
            data={
                "column_id": str(columns[0].id),
                "new_column_name": "Vector Result",
                "sub_type": "pinecone",
                "api_key": str(secret.id),
                "index_name": "test-index",
                "top_k": 5,
                "embedding_config": {
                    "type": "openai",
                    "model": "text-embedding-3-small",
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "COMPOSE_PROFILES" in json.dumps(response.json())
        mock_task.assert_not_called()
        assert not Column.objects.filter(
            dataset=dataset, name="Vector Result", deleted=False
        ).exists()

    def _check_vector_failure(self, failure, *, rerun=False, preview=False):
        dataset, (source,), rows = self.create_test_dataset(num_columns=1, num_rows=2)
        destination = Column.objects.create(
            dataset=dataset,
            name="Matches",
            data_type=source.data_type,
            source=source.source,
        )
        if rerun:
            # A rerun may have both a stale cell and a newly added row.
            Cell.objects.create(
                dataset=dataset, column=destination, row=rows[0], value="stale"
            )
        if failure != "missing key":
            ApiKey.objects.create(
                organization=self.organization,
                workspace=self.workspace,
                provider="huggingface",
                key="fixture",
            )
        config = {
            "column_id": str(source.id),
            "sub_type": "pinecone",
            "embedding_config": {
                "type": "huggingface",
                "model": "not/a/hub-id" if failure == "model" else "owner/model",
            },
        }
        reason = {
            "model": "The embedding model must be a Hugging Face model id, like owner/name.",
            "missing key": "API key not configured for huggingface. Please add your API key in settings.",
            "index": "index unavailable",
        }[failure]

        def submit(fn, *args):
            future: Future[object] = Future()
            future.set_result(fn(*args))
            return future

        with (
            patch("model_hub.views.dynamic_columns.ThreadPoolExecutor") as pool,
            patch("model_hub.views.dynamic_columns.require_serving"),
            patch(
                "agentic_eval.core.embeddings.serving_client.serving_available",
                return_value=True,
            ),
            patch("requests.Session.post") as post,
            patch(
                "model_hub.views.dynamic_columns.AddVectorDBColumnView._query_pinecone",
                side_effect=RuntimeError("index unavailable"),
            ) as query,
        ):
            pool.return_value.__enter__.return_value.submit.side_effect = submit
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"embeddings": [[0.1, 0.2]]}
            if preview:
                url = reverse(
                    "preview-dataset-operation",
                    kwargs={"dataset_id": dataset.id, "operation_type": "vector_db"},
                )
                response = self.client.post(
                    url, {"column_id": str(source.id), "config": config}, format="json"
                )
                assert response.status_code == status.HTTP_200_OK
                result = response.json()["result"]["preview_results"]
                assert [item.get("details") for item in result] == [
                    {"reason": reason}
                ] * len(rows)
                assert all(reason in item["output"] for item in result)
            else:
                add_vector_db_column_async._original_func(
                    config,
                    dataset.id,
                    1,
                    source.id,
                    self.organization.id,
                    destination.id,
                    self.workspace.id,
                    is_rerun=rerun,
                )
                cells = list(Cell.objects.filter(column=destination))
                assert len(cells) == len(rows)
                assert [cell.status for cell in cells] == [
                    CellStatus.ERROR.value
                ] * len(rows)
                assert all(
                    cell.value is None
                    and isinstance(cell.value_infos, str)
                    and json.loads(cell.value_infos) == {"reason": reason}
                    for cell in cells
                )
                destination.refresh_from_db()
                assert destination.status == StatusType.FAILED.value
            assert (
                query.call_count
                == post.call_count
                == (len(rows) if failure == "index" else 0)
            )

    def test_worker_refused_model(self):
        self._check_vector_failure("model")

    def test_worker_refused_model_rerun(self):
        self._check_vector_failure("model", rerun=True)

    def test_worker_missing_key(self):
        self._check_vector_failure("missing key")

    def test_worker_missing_key_rerun(self):
        self._check_vector_failure("missing key", rerun=True)

    def test_worker_index_failure(self):
        self._check_vector_failure("index")

    def test_worker_index_failure_rerun(self):
        self._check_vector_failure("index", rerun=True)

    def test_vector_preview_reports_reason(self):
        self._check_vector_failure("index", preview=True)

    def _vector_db_request(self):
        dataset, columns, _ = self.create_test_dataset()
        secret = SecretModel.objects.create(
            name="Test Pinecone Key",
            key="test-pinecone-api-key",
            organization=self.organization,
        )
        url = reverse("add_vector_db_column", kwargs={"dataset_id": str(dataset.id)})
        data = {
            "column_id": str(columns[0].id),
            "new_column_name": "Vector Result",
            "sub_type": "pinecone",
            "api_key": str(secret.id),
            "index_name": "test-index",
        }
        return dataset, url, data

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_vector_db_refuses_a_hugging_face_model_that_is_not_a_hub_id(
        self, mock_task
    ):
        dataset, url, data = self._vector_db_request()
        for model in ["/srv/model", "../model", "owner/name/extra"]:
            data["embedding_config"] = {"type": "huggingface", "model": model}
            response = self.client.post(url, data=data, format="json")
            assert response.status_code == status.HTTP_400_BAD_REQUEST, model
            assert "Hugging Face model id" in json.dumps(response.json())
        assert not Column.objects.filter(
            dataset=dataset, name="Vector Result", deleted=False
        ).exists()
        mock_task.assert_not_called()

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_vector_db_refuses_an_empty_list_embedding_config(self, mock_task):
        dataset, url, data = self._vector_db_request()
        data["embedding_config"] = []
        response = self.client.post(url, data=data, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert b"Hugging Face model id" in response.content
        assert not Column.objects.filter(
            dataset=dataset, name="Vector Result", deleted=False
        ).exists()
        mock_task.assert_not_called()

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_vector_db_accepts_a_hugging_face_hub_id(self, mock_task):
        _, url, data = self._vector_db_request()
        data["embedding_config"] = {
            "type": "huggingface",
            "model": "BAAI/bge-small-en-v1.5",
        }
        response = self.client.post(url, data=data, format="json")
        assert response.status_code == status.HTTP_200_OK
        mock_task.assert_called_once()
