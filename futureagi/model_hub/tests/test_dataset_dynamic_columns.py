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
import time
import uuid
from copy import deepcopy
from unittest.mock import Mock, patch

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.api_key import SecretModel
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.openai_tools import Tools
from model_hub.views import develop_dataset, dynamic_columns
from model_hub.views.dynamic_columns import (
    AddApiColumnView,
    ExecutePythonCodeView,
    ExtractEntitiesView,
    ExtractJsonColumnView,
)
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context


@pytest.mark.django_db
class DynamicColumnsBaseTestCase(APITestCase):
    """Base test case for Dynamic Columns API tests."""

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

    def _assert_run_prompt_tools(self, row, config, expected_tools):
        branch = {"branch_node_config": {"type": "run_prompt", "config": config}}
        original_branch = deepcopy(branch)
        response = ("tool result", {"cost": 0})
        for views in (dynamic_columns, develop_dataset):
            with self.subTest(module=views.__name__, config=config):
                with patch.object(views, "RunPrompt") as run_prompt:
                    run_prompt.return_value.litellm_response.return_value = response
                    result = views.ConditionalColumnView()._process_branch(
                        row, branch, org_id=self.organization.id
                    )
                assert result == response
                run_prompt.assert_called_once()
                assert run_prompt.call_args.kwargs["tools"] == expected_tools
                assert run_prompt.call_args.kwargs["tool_choice"] == config.get(
                    "tool_choice"
                )
                run_prompt.return_value.litellm_response.assert_called_once_with()
                assert branch == original_branch

    def test_run_prompt_branch_resolves_saved_tools(self):
        """Both conditional paths must send function envelopes, not stored IDs."""
        _, _, rows = self.create_test_dataset(num_columns=0, num_rows=1)
        parameters = {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        }
        tool = Tools.objects.create(
            name="Lookup weather",
            description="Find weather for a city",
            config={"parameters": parameters},
            organization=self.organization,
            workspace=self.workspace,
        )
        expected_tools = [
            {
                "type": "function",
                "function": {
                    "name": "Lookup_weather",
                    "description": tool.description,
                    "parameters": parameters,
                },
            }
        ]
        for tool_choice in ("auto", "required"):
            self._assert_run_prompt_tools(
                rows[0],
                {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "Weather in Paris?"}],
                    "tools": [{"id": str(tool.id)}],
                    "tool_choice": tool_choice,
                },
                expected_tools,
            )

    def test_run_prompt_branch_without_tools(self):
        """Missing, null and empty tool selections still execute the prompt."""
        _, _, rows = self.create_test_dataset(num_columns=0, num_rows=1)
        for selection in ({}, {"tools": None}, {"tools": []}):
            self._assert_run_prompt_tools(
                rows[0],
                {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "Hello"}],
                    **selection,
                },
                [],
            )

    def test_run_prompt_branch_tools_are_dataset_scoped(self):
        """Background execution must not resolve another tenant's saved tools."""
        dataset, _, rows = self.create_test_dataset(num_columns=0, num_rows=1)
        dataset.workspace = self.workspace
        dataset.save(update_fields=["workspace"])
        other_workspace = Workspace.objects.create(
            name="Other workspace",
            organization=self.organization,
            created_by=self.user,
        )
        tools = [
            Tools.no_workspace_objects.create(
                name=name,
                description=name,
                config={"parameters": {"type": "object", "properties": {}}},
                organization=organization,
                workspace=workspace,
                deleted=deleted,
            )
            for name, organization, workspace, deleted in (
                ("allowed", self.organization, self.workspace, False),
                ("other_workspace", self.organization, other_workspace, False),
                ("other_org", self.other_organization, self.other_workspace, False),
                ("deleted", self.organization, self.workspace, True),
            )
        ]
        with patch("tfc.utils.base_model.get_current_workspace", return_value=None):
            self._assert_run_prompt_tools(
                rows[0],
                {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "Hello"}],
                    "tools": [{"id": str(tool.id)} for tool in tools]
                    + [{"id": str(uuid.uuid4())}],
                    "tool_choice": "auto",
                },
                [tools[0].as_openai_tool()],
            )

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
    def test_vector_db_accepts_a_hugging_face_hub_id(self, mock_task):
        _, url, data = self._vector_db_request()
        data["embedding_config"] = {
            "type": "huggingface",
            "model": "BAAI/bge-small-en-v1.5",
        }
        response = self.client.post(url, data=data, format="json")
        assert response.status_code == status.HTTP_200_OK
        mock_task.assert_called_once()
