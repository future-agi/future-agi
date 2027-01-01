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
import socket
import time
import uuid
from concurrent.futures import Future
from contextlib import contextmanager
from unittest.mock import Mock, patch

import pytest
import urllib3
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from sentry_sdk.integrations.logging import LoggingIntegration
from structlog.processors import format_exc_info
from structlog.testing import capture_logs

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
from model_hub.models.openai_tools import Tools
from model_hub.utils.api_column_errors import ApiColumnCellError, api_column_error_cell
from model_hub.utils.api_column_request import (
    ADDRESS_REFUSED_MESSAGE,
    HOST_NOT_RESOLVED_MESSAGE,
    INVALID_HEADER_MESSAGE,
    INVALID_METHOD_MESSAGE,
    INVALID_URL_MESSAGE,
    SECRET_NOT_FOUND_MESSAGE,
    URL_CREDENTIALS_MESSAGE,
    VECTOR_DB_UNAVAILABLE_MESSAGE,
    ApiColumnError,
    api_config_error,
    api_url_error,
    check_client_address,
    redirect_message,
    resolve_secret_value,
    send_api_request,
    url_address_error,
    vector_db_config_error,
    weaviate_cluster_url,
)
from model_hub.views import develop_dataset as develop_dataset_views
from model_hub.views.dynamic_columns import (
    AddApiColumnView,
    AddVectorDBColumnView,
    ConditionalColumnView,
    ExecutePythonCodeView,
    ExtractEntitiesView,
    ExtractJsonColumnView,
    add_api_column_async,
    add_vector_db_column_async,
    conditional_column_async,
)
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.tests.sentry_capture import sentry_capture
from tfc.utils.ssrf_guard import _DEFAULT_MAX_BODY_BYTES, HostNotResolved, SsrfBlocked


def _submit_inline(fn, *args):
    """Keep row work on the test transaction's connection."""
    future: Future[object] = Future()
    future.set_result(fn(*args))
    return future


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
        organization = self.organization

        def initial_with_workspace(view_self, request, *args, **view_kwargs):
            # Inject workspace and organization before view processing
            request.workspace = workspace
            request.organization = organization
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

    @override_settings(CUSTOM_CODE_COLUMNS_ENABLED=True)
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

    @override_settings(CUSTOM_CODE_COLUMNS_ENABLED=True)
    def test_missing_main_function(self):
        """A missing main function comes back from the sandbox as a cell error."""
        view = ExecutePythonCodeView()
        dataset, _, rows = self.create_test_dataset()

        # The code-executor's own answer to code without main(); its test is
        # tests/test_code_executor_raw_result.py.
        with patch(
            "agentic_eval.core_evals.fi_utils.sandbox.execute_sandboxed_python",
            return_value={
                "status": "error",
                "data": "Must define evaluate() or main()",
            },
        ):
            result, error_info = view._execute_python_code(rows[0], "x = 1 + 1")

        assert "main" in result.lower()
        assert error_info == {"reason": result}

    @override_settings(CUSTOM_CODE_COLUMNS_ENABLED=True)
    def test_python_column_fails_closed_without_executor(self):
        """With no code-executor reachable, the cell gets the setup error."""
        from agentic_eval.core_evals.fi_utils import sandbox

        _, _, rows = self.create_test_dataset()
        with patch.object(sandbox, "_call_executor_service", return_value=None):
            result, error_info = ExecutePythonCodeView()._execute_python_code(
                rows[0], "def main(**kwargs): return 42"
            )

        assert result == sandbox.EXECUTOR_UNAVAILABLE_MESSAGE
        assert error_info == {"reason": result}

    @override_settings(CUSTOM_CODE_COLUMNS_ENABLED=True)
    def test_python_column_keeps_raw_string_number_and_dict(self):
        from model_hub.views.develop_dataset import (
            ExecutePythonCodeView as LegacyExecutePythonCodeView,
        )

        _, _, rows = self.create_test_dataset()
        for view_class in (ExecutePythonCodeView, LegacyExecutePythonCodeView):
            for raw_value in ("HI THERE", 42, {"score": 42, "label": "answer"}):
                with self.subTest(view=view_class.__module__, raw_value=raw_value):
                    with patch(
                        "agentic_eval.core_evals.fi_utils.sandbox.execute_sandboxed_python",
                        return_value={"status": "success", "data": raw_value},
                    ) as sandbox_call:
                        value, error_info = view_class()._execute_python_code(
                            rows[0], "def main(**kwargs): return 42"
                        )

                    assert value == str(raw_value)
                    assert error_info is None
                    assert sandbox_call.call_args.kwargs["raw_result"] is True


# =============================================================================
# ConditionalColumnView Tests
# =============================================================================
@pytest.mark.django_db
class TestConditionalColumnView(DynamicColumnsBaseTestCase):
    """Tests for ConditionalColumnView."""

    def test_conditional_rerun_records_render_failure_without_calling_provider(self):
        dataset, _, (row,) = self.create_test_dataset(num_rows=1)
        marker = "conditional_rerun_template_marker"
        branches = [
            {
                "branch_type": "else",
                "branch_node_config": {
                    "type": "run_prompt",
                    "config": {
                        "model": "example-model",
                        "configuration": {"template_format": "f-string"},
                        "messages": [{"role": "user", "content": "{" + marker + "}"}],
                    },
                },
            }
        ]
        column = Column.objects.create(
            dataset=dataset,
            name="Conditional prompt",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.CONDITIONAL.value,
        )
        cell = Cell.objects.create(dataset=dataset, column=column, row=row, value="old")

        with (
            patch("model_hub.views.dynamic_columns.ThreadPoolExecutor") as pool,
            patch("model_hub.views.dynamic_columns.RunPrompt") as provider,
            capture_logs(processors=[format_exc_info]) as logs,
        ):
            pool.return_value.__enter__.return_value.submit.side_effect = _submit_inline
            conditional_column_async._original_func(
                branches, dataset.id, 1, column.id, is_rerun=True
            )

        provider.assert_not_called()
        cell.refresh_from_db()
        assert cell.status == CellStatus.ERROR.value
        assert cell.value is None
        assert json.loads(cell.value_infos) == {
            "reason": "Template rendering failed: KeyError."
        }
        [failure] = [r for r in logs if r["event"] == "template_render_failed"]
        assert failure["log_level"] == "error"
        assert failure["category"] == "KeyError"
        assert failure["dataset_id"] == str(dataset.id)
        assert failure["row_id"] == str(row.id)
        assert failure["column_id"] == str(column.id)
        assert {r["event"] for r in logs if r["log_level"] == "debug"} >= {
            "conditional_row_processing",
            "conditional_branch_processing",
        }
        assert all(marker not in str(record) for record in logs)

    def test_evaluate_condition_resolves_json_dot_and_array_notation(self):
        """Conditional criteria resolve nested JSON dot and array paths."""
        _, columns, rows = self.create_test_dataset(num_columns=1, num_rows=1)
        column = columns[0]
        row = rows[0]
        cell = Cell.objects.get(row=row, column=column)
        cell.value = json.dumps(
            {
                "user": {"tier": "pro"},
                "items": [{"name": "alpha"}],
                "score": 95,
            }
        )
        cell.save()

        captured_prompts = []

        class _FakeRunPrompt:
            def __init__(self, **kwargs):
                captured_prompts.append(kwargs["messages"][0]["content"])

            def litellm_response(self):
                return "True", {}

        view = ConditionalColumnView()
        with patch(
            "model_hub.views.dynamic_columns.RunPrompt", side_effect=_FakeRunPrompt
        ):
            assert (
                view._evaluate_condition(
                    f"{{{{{column.id}.user.tier}}}} == 'pro' and "
                    f"{{{{ {column.id}.items[0].name }}}} == 'alpha' and "
                    f"{{{{{column.id}.missing}}}} == ''",
                    row,
                )
                is True
            )

        assert len(captured_prompts) == 1
        assert "pro == 'pro'" in captured_prompts[0]
        assert "alpha == 'alpha'" in captured_prompts[0]
        assert " == ''" in captured_prompts[0]

    def test_develop_dataset_evaluate_condition_resolves_json_dot_and_array_notation(
        self,
    ):
        """develop_dataset.ConditionalColumnView (used by its conditional_column_async
        Temporal activity) also resolves nested JSON dot and array paths."""
        from model_hub.views.develop_dataset import (
            ConditionalColumnView as DevelopConditionalColumnView,
        )

        _, columns, rows = self.create_test_dataset(num_columns=1, num_rows=1)
        column = columns[0]
        row = rows[0]
        cell = Cell.objects.get(row=row, column=column)
        cell.value = json.dumps(
            {
                "user": {"tier": "pro"},
                "items": [{"name": "alpha"}],
            }
        )
        cell.save()

        captured_prompts = []

        class _FakeRunPrompt:
            def __init__(self, **kwargs):
                captured_prompts.append(kwargs["messages"][0]["content"])

            def litellm_response(self):
                return "True", {}

        view = DevelopConditionalColumnView()
        with patch(
            "model_hub.views.develop_dataset.RunPrompt", side_effect=_FakeRunPrompt
        ):
            assert (
                view._evaluate_condition(
                    f"{{{{{column.id}.user.tier}}}} == 'pro' and "
                    f"{{{{ {column.id}.items[0].name }}}} == 'alpha' and "
                    f"{{{{{column.id}.missing}}}} == ''",
                    row,
                )
                is True
            )

        assert len(captured_prompts) == 1
        assert "pro == 'pro'" in captured_prompts[0]
        assert "alpha == 'alpha'" in captured_prompts[0]
        assert " == ''" in captured_prompts[0]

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


_USE_DEFAULT_WORKSPACE = object()


@pytest.mark.django_db
class TestConditionalBranchTools(DynamicColumnsBaseTestCase):
    """Tool references on a run_prompt branch are sent as full definitions."""

    def _make_tool(self, name="lookup", organization=None, workspace=None, **extra):
        return Tools.objects.create(
            name=name,
            description="Look something up",
            config={
                "type": "object",
                "properties": {"query": {"type": "string"}},
            },
            organization=organization or self.organization,
            workspace=workspace or self.workspace,
            **extra,
        )

    def _run_branch(self, tools, dataset_workspace=_USE_DEFAULT_WORKSPACE):
        dataset, _, rows = self.create_test_dataset()
        dataset.workspace = (
            self.workspace
            if dataset_workspace is _USE_DEFAULT_WORKSPACE
            else dataset_workspace
        )
        dataset.save()
        branch = {
            "branch_type": "if",
            "condition": "true",
            "branch_node_config": {
                "type": "run_prompt",
                "config": {
                    "model": "gpt-4o",
                    "messages": [{"role": "user", "content": "hi"}],
                    "tools": tools,
                    "configuration": {},
                },
            },
        }
        with (
            patch(
                "model_hub.views.dynamic_columns.populate_placeholders",
                side_effect=lambda messages, **kwargs: messages,
            ),
            patch("model_hub.views.dynamic_columns.RunPrompt") as run_prompt,
        ):
            run_prompt.return_value.litellm_response.return_value = ("ok", {})
            result = ConditionalColumnView()._process_branch(
                rows[0], branch, org_id=self.organization.id
            )
        return run_prompt, result

    def test_tool_id_string_resolves_to_definition(self):
        tool = self._make_tool()

        run_prompt, result = self._run_branch([str(tool.id)])

        run_prompt.assert_called_once()
        sent = run_prompt.call_args.kwargs["tools"]
        assert sent == [tool.as_openai_tool()]
        assert str(tool.id) not in sent
        assert result == ("ok", {})

    def test_tool_id_dict_resolves_to_definition(self):
        tool = self._make_tool()

        run_prompt, _ = self._run_branch([{"id": str(tool.id)}])

        assert run_prompt.call_args.kwargs["tools"] == [tool.as_openai_tool()]

    def test_tool_order_is_kept(self):
        first = self._make_tool(name="first")
        second = self._make_tool(name="second")

        run_prompt, _ = self._run_branch([str(second.id), str(first.id)])

        assert run_prompt.call_args.kwargs["tools"] == [
            second.as_openai_tool(),
            first.as_openai_tool(),
        ]

    def test_tool_from_other_organization_is_refused(self):
        foreign = self._make_tool(
            organization=self.other_organization, workspace=self.other_workspace
        )

        run_prompt, result = self._run_branch([str(foreign.id)])

        run_prompt.assert_not_called()
        assert result[0] is None
        assert "unavailable" in result[1]["reason"]

    def test_tool_from_another_workspace_of_the_organization_is_refused(self):
        team_workspace = Workspace.objects.create(
            name="Team Workspace",
            organization=self.organization,
            is_default=False,
            created_by=self.user,
        )
        tool = self._make_tool(workspace=team_workspace)

        run_prompt, result = self._run_branch([str(tool.id)])

        run_prompt.assert_not_called()
        assert result[0] is None
        assert "unavailable" in result[1]["reason"]

    def test_dataset_without_a_workspace_sees_default_workspace_tools(self):
        tool = self._make_tool()

        run_prompt, _ = self._run_branch([str(tool.id)], dataset_workspace=None)

        assert run_prompt.call_args.kwargs["tools"] == [tool.as_openai_tool()]

    def test_dataset_without_a_workspace_sees_no_other_workspace_tool(self):
        team_workspace = Workspace.objects.create(
            name="Team Workspace",
            organization=self.organization,
            is_default=False,
            created_by=self.user,
        )
        tool = self._make_tool(workspace=team_workspace)

        run_prompt, result = self._run_branch([str(tool.id)], dataset_workspace=None)

        run_prompt.assert_not_called()
        assert result[0] is None
        assert "unavailable" in result[1]["reason"]

    def test_deleted_tool_is_refused(self):
        tool = self._make_tool(deleted=True)

        run_prompt, result = self._run_branch([str(tool.id)])

        run_prompt.assert_not_called()
        assert result[0] is None
        assert "unavailable" in result[1]["reason"]

    def test_unknown_tool_id_is_refused(self):
        run_prompt, result = self._run_branch([str(uuid.uuid4())])

        run_prompt.assert_not_called()
        assert result[0] is None
        assert "unavailable" in result[1]["reason"]

    def test_malformed_tool_id_is_refused(self):
        run_prompt, result = self._run_branch(["not-a-uuid"])

        run_prompt.assert_not_called()
        assert result[0] is None
        assert "unavailable" in result[1]["reason"]

    def test_one_missing_tool_refuses_the_whole_selection(self):
        tool = self._make_tool()

        run_prompt, result = self._run_branch([str(tool.id), str(uuid.uuid4())])

        run_prompt.assert_not_called()
        assert result[0] is None

    def test_no_tools_sends_nothing(self):
        for empty in (None, []):
            run_prompt, _ = self._run_branch(empty)

            run_prompt.assert_called_once()
            assert not run_prompt.call_args.kwargs["tools"]

    def test_inline_definition_passes_through(self):
        inline = {
            "type": "function",
            "function": {
                "name": "inline_tool",
                "description": "Already formed",
                "parameters": {"type": "object", "properties": {}},
            },
        }

        run_prompt, _ = self._run_branch([inline])

        assert run_prompt.call_args.kwargs["tools"] == [inline]

    def test_develop_dataset_branch_resolves_saved_tools(self):
        from model_hub.views import develop_dataset

        tool = self._make_tool()
        _, _, rows = self.create_test_dataset(num_columns=0, num_rows=1)
        branch = {
            "branch_node_config": {
                "type": "run_prompt",
                "config": {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "Hello"}],
                    "tools": [{"id": str(tool.id)}],
                    "tool_choice": "auto",
                },
            }
        }
        with patch.object(develop_dataset, "RunPrompt") as run_prompt:
            run_prompt.return_value.litellm_response.return_value = ("ok", {})
            result = develop_dataset.ConditionalColumnView()._process_branch(
                rows[0], branch, org_id=self.organization.id
            )

        run_prompt.assert_called_once()
        assert run_prompt.call_args.kwargs["tools"] == [tool.as_openai_tool()]
        assert result == ("ok", {})

    def test_develop_dataset_branch_refuses_unavailable_tool(self):
        from model_hub.views import develop_dataset

        foreign = self._make_tool(
            organization=self.other_organization, workspace=self.other_workspace
        )
        _, _, rows = self.create_test_dataset(num_columns=0, num_rows=1)
        branch = {
            "branch_node_config": {
                "type": "run_prompt",
                "config": {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "Hello"}],
                    "tools": [{"id": str(foreign.id)}],
                    "tool_choice": "auto",
                },
            }
        }
        with patch.object(develop_dataset, "RunPrompt") as run_prompt:
            result = develop_dataset.ConditionalColumnView()._process_branch(
                rows[0], branch, org_id=self.organization.id
            )

        run_prompt.assert_not_called()
        assert result[0] is None
        assert "unavailable" in result[1]["reason"]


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
        column.source = SourceChoices.VECTOR_DB.value
        column.metadata = {
            "column_id": str(columns[1].id),
            "sub_type": "pinecone",
            "embedding_config": {"type": "huggingface", "model": model},
        }
        column.status = StatusType.COMPLETED.value
        column.save(update_fields=["source", "metadata", "status"])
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
        column.source = SourceChoices.EXTRACTED_JSON.value
        column.metadata = original_metadata
        column.status = StatusType.COMPLETED.value
        column.save(update_fields=["source", "metadata", "status"])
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
        column.source = SourceChoices.CLASSIFICATION.value
        column.metadata = {
            "labels": labels,
            "language_model_id": "gpt-4o",
            "column_id": str(columns[1].id),
            "concurrency": 7,
        }
        column.status = StatusType.COMPLETED.value
        column.save(update_fields=["source", "metadata", "status"])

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
        column.source = SourceChoices.API_CALL.value
        column.metadata = {
            "url": "https://example.com/data",
            "method": "GET",
            "output_type": "string",
            "params": {"q": "status"},
            "headers": {},
            "body": {},
            "concurrency": 3,
        }
        column.save(update_fields=["source", "metadata"])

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
        column.source = SourceChoices.CLASSIFICATION.value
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
        """Test _process_cell with missing JSON key yields an empty cell."""
        view = ExtractJsonColumnView()
        dataset, column, rows = self.create_json_dataset()
        cell = Cell.objects.get(row=rows[0], column=column)

        result = view._process_cell(cell, "nonexistent")

        assert result is None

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
PUBLIC_IP = "203.0.113.10"
SECRET_MESSAGE = SECRET_NOT_FOUND_MESSAGE
SECRET_FAILURE = (
    SECRET_MESSAGE,
    {"reason": SECRET_MESSAGE, "error_code": "secret_unavailable"},
)
UNEXPECTED_MESSAGE = "Unexpected error while calling the API."
REQUEST_INVALID_MESSAGE = "The API request could not be sent as configured."
INVALID_RESPONSE_MESSAGE = "The API response could not be read."
HTTP_500_MESSAGE = "API request failed with status 500."
HTTP_500_INFOS = {
    "reason": HTTP_500_MESSAGE,
    "error_code": "http_error",
    "response_status": 500,
}
CONNECTION_MESSAGE = "Could not connect to the API host."


def _api_config(
    *, url=API_URL, method="GET", params=None, headers=None, output_type="string"
):
    return {
        "url": url,
        "method": method,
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


@contextmanager
def _public_pool(*outcomes):
    """Every host resolves to a public address and the pinned pool is a mock:
    each request gets the next outcome, raised when it is an exception."""
    with (
        patch(
            "tfc.utils.ssrf_guard._resolve_pinned_ip", return_value=PUBLIC_IP
        ) as resolve,
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        open_pool.return_value.request.side_effect = list(outcomes)
        yield resolve, open_pool


def _ok_upstream(text="ok"):
    return _upstream(200, text.encode())


# Transport errors from the pool. Their text holds the full request URL.
def _protocol_error():
    return urllib3.exceptions.ProtocolError(f"Connection aborted: {LEAKY_URL}")


def _new_connection_error():
    return urllib3.exceptions.NewConnectionError(
        None, f"Failed to establish a new connection: {LEAKY_URL}"
    )


def _connect_timeout():
    return urllib3.exceptions.ConnectTimeoutError(f"Connect timed out: {LEAKY_URL}")


def _read_timeout():
    return urllib3.exceptions.ReadTimeoutError(None, LEAKY_URL, "Read timed out.")


def _ssl_error():
    return urllib3.exceptions.SSLError(f"certificate verify failed: {LEAKY_URL}")


# Plain ValueErrors that safe_fetch does not wrap. http.client's text for a
# refused header value holds the value itself.
def _header_value_error():
    return ValueError(f"Invalid header value b'{SECRET_VALUE}\\n'")


def _header_encode_error():
    return UnicodeEncodeError(
        "latin-1", f"{SECRET_VALUE}’", 20, 21, "ordinal not in range(256)"
    )


def _oversized_upstream():
    """A 200 whose body streams past safe_fetch's size limit."""
    response = _upstream(200)
    chunk = b"x" * (1024 * 1024)
    response.stream.return_value = iter(
        [chunk] * (_DEFAULT_MAX_BODY_BYTES // len(chunk) + 1)
    )
    return response


def _undecodable_upstream():
    """A 200 whose gzip body does not decode, after the request was sent."""
    response = _upstream(200, headers={"Content-Encoding": "gzip"})
    response.stream.side_effect = urllib3.exceptions.DecodeError(
        "Received response with content-encoding: gzip, but failed to decode it."
    )
    return response


def _long_integer_upstream():
    """A 200 JSON body json.loads refuses with a plain ValueError (Python
    limits int parsing to 4300 digits by default)."""
    return _ok_upstream('{"n": ' + "1" * 5000 + "}")


def _submit_inline(fn, *args):
    future: Future[object] = Future()
    try:
        future.set_result(fn(*args))
    except ApiColumnError as exc:
        future.set_exception(exc)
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
        lambda: _upstream(500),
        "http_error",
        "API request failed with status 500.",
        id="http_error",
    ),
    pytest.param(
        _protocol_error,
        "connection_error",
        "Could not connect to the API host.",
        id="connection_error",
    ),
    pytest.param(
        _new_connection_error,
        "connection_error",
        "Could not connect to the API host.",
        id="connection_refused",
    ),
    pytest.param(
        _connect_timeout,
        "timeout",
        "The API did not respond in time.",
        id="connect_timeout",
    ),
    pytest.param(
        _read_timeout,
        "timeout",
        "The API did not respond in time.",
        id="read_timeout",
    ),
    pytest.param(
        _ssl_error,
        "tls_error",
        "Could not establish a secure (TLS) connection to the API host.",
        id="ssl_error",
    ),
    pytest.param(
        lambda: _ok_upstream(f"<html>{SECRET_VALUE}</html>"),
        "invalid_json",
        "The API response was not valid JSON.",
        id="invalid_json",
    ),
    pytest.param(
        _oversized_upstream,
        "response_too_large",
        "The API response was too large.",
        id="response_too_large",
    ),
    pytest.param(
        _undecodable_upstream,
        "invalid_response",
        INVALID_RESPONSE_MESSAGE,
        id="undecodable_body",
    ),
    pytest.param(
        _long_integer_upstream,
        "invalid_response",
        INVALID_RESPONSE_MESSAGE,
        id="integer_over_digit_limit",
    ),
    pytest.param(
        _header_value_error,
        "request_invalid",
        REQUEST_INVALID_MESSAGE,
        id="invalid_header_value",
    ),
    pytest.param(
        _header_encode_error,
        "request_invalid",
        REQUEST_INVALID_MESSAGE,
        id="non_latin1_header_value",
    ),
]

# Both copies of the create task: the module whose ThreadPoolExecutor is
# patched, the activity, and its extra keyword arguments.
API_COLUMN_WORKERS = [
    pytest.param(
        "dynamic_columns",
        add_api_column_async,
        {"is_rerun": False},
        id="dynamic_columns",
    ),
    pytest.param(
        "develop_dataset",
        develop_dataset_views.add_api_column_async,
        {},
        id="develop_dataset",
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
        self, api_dataset, caplog, sentry_transport
    ):
        dataset, _, _ = api_dataset

        with patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool:
            result = AddApiColumnView()._make_api_call(
                None, _missing_secret_config(), dataset=dataset
            )

        open_pool.assert_not_called()
        assert result == SECRET_FAILURE
        _assert_handled_quietly(caplog, sentry_transport, "secret_unavailable")

    def test_malformed_secret_id_matches_missing_message(
        self, api_dataset, caplog, sentry_transport
    ):
        dataset, _, _ = api_dataset
        config = _api_config(
            headers={"Authorization": {"type": "Secret", "value": "not-a-uuid"}}
        )

        with patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool:
            result = AddApiColumnView()._make_api_call(None, config, dataset=dataset)

        open_pool.assert_not_called()
        assert result == SECRET_FAILURE
        _assert_handled_quietly(caplog, sentry_transport, "secret_unavailable")

    def test_deleted_secret_param_matches_missing_message(
        self, api_dataset, organization, workspace, caplog, sentry_transport
    ):
        dataset, _, _ = api_dataset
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

        with patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool:
            result = AddApiColumnView()._make_api_call(None, config, dataset=dataset)

        open_pool.assert_not_called()
        assert result == SECRET_FAILURE
        assert SECRET_VALUE not in json.dumps(result)
        _assert_handled_quietly(caplog, sentry_transport, "secret_unavailable")

    @pytest.mark.parametrize(
        ("make_outcome", "error_code", "message"), REQUEST_FAILURES
    )
    def test_request_failures_are_handled_cell_errors(
        self, make_outcome, error_code, message, caplog, sentry_transport
    ):
        config = _api_config(params=_leaky_params(), output_type="object")

        with _public_pool(make_outcome()) as (_, open_pool):
            result = AddApiColumnView()._make_api_call(None, config)

        request = open_pool.return_value.request
        request.assert_called_once()
        assert f"api_key={SECRET_VALUE}" in request.call_args.args[1]
        expected_infos = {"reason": message, "error_code": error_code}
        if error_code == "http_error":
            expected_infos["response_status"] = 500
        assert result == (message, expected_infos)
        assert SECRET_VALUE not in json.dumps(result)
        assert API_HOST not in json.dumps(result)
        _assert_handled_quietly(caplog, sentry_transport, error_code)

    def test_unsupported_method_is_a_handled_cell_error(self, caplog, sentry_transport):
        config = _api_config(method="TRACE", params=_leaky_params())

        with _public_pool() as (resolve, open_pool):
            result = AddApiColumnView()._make_api_call(None, config)

        resolve.assert_not_called()
        open_pool.assert_not_called()
        assert result == (
            INVALID_METHOD_MESSAGE,
            {"reason": INVALID_METHOD_MESSAGE, "error_code": "request_invalid"},
        )
        _assert_handled_quietly(caplog, sentry_transport, "request_invalid")

    def test_refused_address_is_a_handled_cell_error(self, caplog, sentry_transport):
        config = _api_config(params=_leaky_params())

        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("10.0.0.5", 0))],
            ) as resolve,
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            result = AddApiColumnView()._make_api_call(None, config)

        resolve.assert_called_once()
        open_pool.assert_not_called()
        assert result == (
            ADDRESS_REFUSED_MESSAGE,
            {"reason": ADDRESS_REFUSED_MESSAGE, "error_code": "address_refused"},
        )
        _assert_handled_quietly(caplog, sentry_transport, "address_refused")

    def test_bad_port_is_a_handled_cell_error(self, caplog, sentry_transport):
        config = _api_config(url=f"https://{API_HOST}:99999/v1", params=_leaky_params())

        with _public_pool() as (resolve, open_pool):
            result = AddApiColumnView()._make_api_call(None, config)

        resolve.assert_not_called()
        open_pool.assert_not_called()
        assert result == (
            ADDRESS_REFUSED_MESSAGE,
            {"reason": ADDRESS_REFUSED_MESSAGE, "error_code": "address_refused"},
        )
        _assert_handled_quietly(caplog, sentry_transport, "address_refused")

    def test_secret_header_with_newline_is_a_handled_cell_error(
        self, api_dataset, organization, workspace, caplog, sentry_transport
    ):
        dataset, _, _ = api_dataset
        secret = SecretModel.objects.create(
            name="Pasted API key",
            key=f"{SECRET_VALUE}\nX-Injected: 1",
            organization=organization,
            workspace=workspace,
        )
        config = _api_config(
            headers={"Authorization": {"type": "Secret", "value": str(secret.id)}}
        )

        with _public_pool(_header_value_error()) as (_, open_pool):
            result = AddApiColumnView()._make_api_call(None, config, dataset=dataset)

        open_pool.assert_not_called()
        assert result[1]["error_code"] == "request_invalid"
        assert SECRET_VALUE not in json.dumps(result)
        _assert_handled_quietly(caplog, sentry_transport, "request_invalid")

    def test_unexpected_exception_still_reaches_sentry(self, caplog, sentry_transport):
        with patch(
            "model_hub.views.dynamic_columns.send_api_request",
            side_effect=RuntimeError("synthetic failure"),
        ):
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

        with patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool:
            _run_api_worker(
                "dynamic_columns",
                add_api_column_async,
                _missing_secret_config(),
                dataset.id,
                1,
                column.id,
                is_rerun=False,
            )

        open_pool.assert_not_called()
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
        outcomes = [_ok_upstream("first"), _protocol_error(), _ok_upstream("third")]

        with _public_pool(*outcomes):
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

        with _public_pool(*[_ok_upstream("ok") for _ in rows]):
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

    def test_worker_rerun_missing_secret_fails_every_cell(
        self, api_dataset, caplog, sentry_transport
    ):
        dataset, column, rows = api_dataset
        # The last row has no cell yet, as for a row added after the first run.
        _running_cells(dataset, column, rows[:2])

        with patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool:
            _run_api_worker(
                "dynamic_columns",
                add_api_column_async,
                _missing_secret_config(),
                dataset.id,
                1,
                column.id,
                is_rerun=True,
            )

        open_pool.assert_not_called()
        cells = list(Cell.objects.filter(column=column))
        assert sorted(cell.row_id for cell in cells) == sorted(row.id for row in rows)
        for cell in cells:
            assert cell.status == CellStatus.ERROR.value
            assert cell.value is None
            assert json.loads(cell.value_infos) == SECRET_FAILURE[1]
        column.refresh_from_db()
        assert column.status == StatusType.FAILED.value
        _assert_handled_quietly(
            caplog, sentry_transport, "secret_unavailable", count=len(rows)
        )

    def test_preview_api_call_missing_secret(
        self, auth_client, api_dataset, sentry_transport
    ):
        dataset, _, _ = api_dataset
        url = reverse(
            "preview-dataset-operation",
            kwargs={"dataset_id": dataset.id, "operation_type": "api_call"},
        )

        with patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool:
            response = auth_client.post(
                url, {"config": _missing_secret_config()}, format="json"
            )

        # The config is checked before any row is run.
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert SECRET_NOT_FOUND_MESSAGE in json.dumps(response.json())
        open_pool.assert_not_called()
        assert sentry_transport.events == []

    def test_preview_api_call_request_failure_shows_only_the_safe_reason(
        self, auth_client, api_dataset, caplog, sentry_transport
    ):
        dataset, _, rows = api_dataset
        url = reverse(
            "preview-dataset-operation",
            kwargs={"dataset_id": dataset.id, "operation_type": "api_call"},
        )
        # Valid, so the config check passes; the secret is in the query string.
        config = _api_config(params=_leaky_params())

        with _public_pool(*[_protocol_error() for _ in rows]) as (_, open_pool):
            response = auth_client.post(url, {"config": config}, format="json")

        assert response.status_code == status.HTTP_200_OK
        request = open_pool.return_value.request
        assert request.call_count == len(rows)
        assert f"api_key={SECRET_VALUE}" in request.call_args.args[1]
        results = response.json()["result"]["preview_results"]
        assert len(results) == len(rows)
        expected = [
            CONNECTION_MESSAGE,
            {"reason": CONNECTION_MESSAGE, "error_code": "connection_error"},
        ]
        outputs = [json.loads(result["output"]) for result in results]
        assert outputs == [expected] * len(rows)
        response_text = json.dumps(response.json())
        assert SECRET_VALUE not in response_text
        assert API_HOST not in response_text
        _assert_handled_quietly(
            caplog, sentry_transport, "connection_error", count=len(rows)
        )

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

        with patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool:
            value, value_infos = ConditionalColumnView()._process_row(
                rows[0], branches, org_id=organization.id
            )

        open_pool.assert_not_called()
        # The conditional worker stores a result with a "reason" as an ERROR
        # cell; a None value would instead read as "no branch matched".
        assert value == SECRET_MESSAGE
        assert value_infos == SECRET_FAILURE[1]

    def test_legacy_make_api_call_sanitizes_http_error(self, caplog, sentry_transport):
        config = _api_config(params=_leaky_params())

        with _public_pool(_upstream(502)) as (_, open_pool):
            view = develop_dataset_views.AddApiColumnView()
            result = view._make_api_call(None, config)

        request = open_pool.return_value.request
        request.assert_called_once()
        assert f"api_key={SECRET_VALUE}" in request.call_args.args[1]
        message = "API request failed with status 502."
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

        with patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool:
            _run_api_worker(
                "develop_dataset",
                develop_dataset_views.add_api_column_async,
                _missing_secret_config(),
                dataset.id,
                1,
                column.id,
            )

        open_pool.assert_not_called()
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

    @pytest.mark.parametrize(("module", "task", "kwargs"), API_COLUMN_WORKERS)
    def test_worker_create_http_error_fails_every_cell(
        self, api_dataset, module, task, kwargs, caplog, sentry_transport
    ):
        dataset, column, rows = api_dataset

        with _public_pool(*[_upstream(500) for _ in rows]) as (_, open_pool):
            _run_api_worker(
                module,
                task,
                _api_config(params=_leaky_params()),
                dataset.id,
                1,
                column.id,
                **kwargs,
            )

        assert open_pool.return_value.request.call_count == len(rows)
        cells = list(Cell.objects.filter(column=column))
        assert sorted(cell.row_id for cell in cells) == sorted(row.id for row in rows)
        for cell in cells:
            assert cell.status == CellStatus.ERROR.value
            assert cell.value is None
            assert json.loads(cell.value_infos) == HTTP_500_INFOS
        column.refresh_from_db()
        assert column.status == StatusType.FAILED.value
        _assert_handled_quietly(caplog, sentry_transport, "http_error", count=len(rows))

    @pytest.mark.parametrize(("module", "task", "kwargs"), API_COLUMN_WORKERS)
    def test_worker_create_partial_failure(
        self, api_dataset, module, task, kwargs, caplog, sentry_transport
    ):
        dataset, column, rows = api_dataset
        outcomes = [_ok_upstream("ok"), _upstream(500), _ok_upstream("ok")]

        with _public_pool(*outcomes):
            _run_api_worker(
                module,
                task,
                _api_config(params=_leaky_params()),
                dataset.id,
                1,
                column.id,
                **kwargs,
            )

        # The develop_dataset copy does not order its rows, so the failed cell
        # is found by its status rather than by its row.
        cells = list(Cell.objects.filter(column=column))
        assert sorted(cell.row_id for cell in cells) == sorted(row.id for row in rows)
        errors = [cell for cell in cells if cell.status == CellStatus.ERROR.value]
        passes = [cell for cell in cells if cell.status == CellStatus.PASS.value]
        assert len(errors) == 1
        assert len(passes) == 2
        assert errors[0].value is None
        assert json.loads(errors[0].value_infos) == HTTP_500_INFOS
        for cell in passes:
            assert cell.value == "ok"
            assert json.loads(cell.value_infos) == {"response_status": 200}
        column.refresh_from_db()
        assert column.status == StatusType.PARTIAL_COMPLETED.value
        _assert_handled_quietly(caplog, sentry_transport, "http_error")

    def test_legacy_worker_success_completes(self, api_dataset, sentry_transport):
        dataset, column, rows = api_dataset

        with _public_pool(*[_ok_upstream("ok") for _ in rows]):
            _run_api_worker(
                "develop_dataset",
                develop_dataset_views.add_api_column_async,
                _api_config(),
                dataset.id,
                1,
                column.id,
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
            pool.return_value.__enter__.return_value.submit.side_effect = _submit_inline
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
            if failure == "index":
                # The key lookup is given the row's dataset as its scope.
                assert query.call_args.args[2] == dataset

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


# =============================================================================
# API column: outbound address and secret scope
# =============================================================================
# What each test host resolves to; the resolver is patched, so no DNS is used.
_ANSWERS = {
    "169.254.169.254": "169.254.169.254",
    "metadata.google.internal": "169.254.169.254",
    "127.0.0.1": "127.0.0.1",
    "10.0.0.5": "10.0.0.5",
    "internal.example.com": "10.0.0.5",
}


def _getaddrinfo(host, *args, **kwargs):
    return [(2, 1, 6, "", (_ANSWERS[host], 0))]


def _upstream(status_code, body=b"", headers=None):
    """A urllib3-like response from the pinned connection pool."""
    response = Mock()
    response.status = status_code
    response.headers = urllib3.HTTPHeaderDict(headers or {})
    response.stream.return_value = iter([body] if body else [])
    return response


def _cell_error(message, error_code):
    """The value_infos of an API-call cell that failed with ``message``."""
    return {"reason": message, "error_code": error_code}


@pytest.mark.django_db
class TestApiColumnOutbound(DynamicColumnsBaseTestCase):
    """API-call columns reach only public addresses and own-scope secrets."""

    internal_urls = [
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://127.0.0.1:8000/",
        "http://10.0.0.5/internal",
    ]

    def _config(self, url, **extra):
        return {"url": url, "method": "GET", "output_type": "string", **extra}

    def _secret_header(self, secret_id):
        return {"X-Api-Key": {"type": "Secret", "value": str(secret_id)}}

    def _other_organization_secret(self):
        return SecretModel.no_workspace_objects.create(
            name="Other organization key",
            key="other-organization-value",
            organization=self.other_organization,
            workspace=self.other_workspace,
        )

    def _api_column(self, dataset, name="API Result"):
        return Column.objects.create(
            dataset=dataset,
            name=name,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.API_CALL.value,
        )

    def _run_cells(self, dataset, column, config, *, older_copy=False):
        """Run the worker task in this thread; return the column's cells.
        ``older_copy`` runs the task of the same name in develop_dataset."""

        def submit(fn, *args):
            future: Future[object] = Future()
            try:
                future.set_result(fn(*args))
            except ApiColumnError as exc:
                future.set_exception(exc)
            return future

        if older_copy:
            task = develop_dataset_views.add_api_column_async
            target = "model_hub.views.develop_dataset.ThreadPoolExecutor"
        else:
            task = add_api_column_async
            target = "model_hub.views.dynamic_columns.ThreadPoolExecutor"
        with patch(target) as pool:
            pool.return_value.__enter__.return_value.submit.side_effect = submit
            task._original_func(config, dataset.id, 1, column.id)
        return list(Cell.objects.filter(column=column).order_by("row__order"))

    def _save(self, dataset, name, config):
        url = reverse("add-api-column", kwargs={"dataset_id": str(dataset.id)})
        return self.client.post(
            url, data={"column_name": name, "config": config}, format="json"
        )

    @patch("model_hub.views.dynamic_columns.add_api_column_async.delay")
    def test_internal_addresses_are_refused_at_save(self, mock_task):
        dataset, _, _ = self.create_test_dataset()

        with (
            patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve,
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            for index, target in enumerate(self.internal_urls):
                with self.subTest(target=target):
                    response = self._save(dataset, f"API {index}", self._config(target))
                    assert response.status_code == status.HTTP_400_BAD_REQUEST
                    assert ADDRESS_REFUSED_MESSAGE in json.dumps(response.json())

        resolve.assert_not_called()
        open_pool.assert_not_called()
        mock_task.assert_not_called()
        assert not Column.objects.filter(
            dataset=dataset, source=SourceChoices.API_CALL.value
        ).exists()

    @patch("model_hub.views.dynamic_columns.add_api_column_async.delay")
    def test_url_must_be_http_with_a_host(self, mock_task):
        dataset, _, _ = self.create_test_dataset()

        for index, target in enumerate(
            ["file:///tmp/data.txt", "ftp://example.com/x", "https:///path"]
        ):
            with self.subTest(target=target):
                response = self._save(dataset, f"API {index}", self._config(target))
                assert response.status_code == status.HTTP_400_BAD_REQUEST

        mock_task.assert_not_called()

    def test_internal_addresses_fail_the_cell_at_run_time(self):
        """Covers configs saved before the save-time check, and a public-looking
        name that resolves to a private address (only seen at connect time)."""
        dataset, _, rows = self.create_test_dataset(num_rows=2)

        targets = [*self.internal_urls, "https://internal.example.com/data"]
        for index, target in enumerate(targets):
            with (
                self.subTest(target=target),
                patch(
                    "tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_getaddrinfo
                ) as resolve,
                patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
            ):
                column = self._api_column(dataset, name=f"API {index}")
                cells = self._run_cells(dataset, column, self._config(target))

                if "metadata.google.internal" in target:
                    resolve.assert_not_called()
                else:
                    assert resolve.called
                open_pool.assert_not_called()
                assert [cell.value for cell in cells] == [None] * len(rows)
                assert [cell.status for cell in cells] == [
                    CellStatus.ERROR.value
                ] * len(rows)
                refused = _cell_error(ADDRESS_REFUSED_MESSAGE, "address_refused")
                assert all(json.loads(cell.value_infos) == refused for cell in cells)

    @patch("model_hub.views.dynamic_columns.add_api_column_async.delay")
    def test_name_resolving_to_internal_address_is_saved_without_lookup(
        self, mock_task
    ):
        dataset, _, _ = self.create_test_dataset()

        with patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve:
            response = self._save(
                dataset, "API", self._config("https://internal.example.com/data")
            )

        assert response.status_code == status.HTTP_200_OK
        resolve.assert_not_called()
        mock_task.assert_called_once()

    def test_public_address_response_lands_in_the_cell(self):
        dataset, _, rows = self.create_test_dataset(num_rows=2)
        column = self._api_column(dataset)
        config = self._config(
            "https://api.example.com/v1/answer",
            params={"q": {"type": "PlainText", "value": "a b"}},
        )

        with (
            patch(
                "tfc.utils.ssrf_guard._resolve_pinned_ip",
                return_value="203.0.113.10",
            ) as resolve,
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            open_pool.return_value.request.side_effect = lambda *a, **k: _upstream(
                200, b'{"answer": 42}', {"Content-Type": "application/json"}
            )
            cells = self._run_cells(dataset, column, config)

        assert [cell.value for cell in cells] == ['{"answer": 42}'] * len(rows)
        assert all(
            json.loads(cell.value_infos) == {"response_status": 200} for cell in cells
        )
        resolve.assert_called_with("api.example.com")
        open_pool.assert_called_with(
            "https", "203.0.113.10", "api.example.com", 443, 30
        )
        request = open_pool.return_value.request.call_args
        assert request.args == ("GET", "/v1/answer?q=a+b")
        assert request.kwargs["headers"]["Host"] == "api.example.com"
        assert request.kwargs["redirect"] is False

    def test_object_output_is_parsed_from_a_public_response(self):
        dataset, _, rows = self.create_test_dataset(num_rows=1)
        cell = Cell(dataset_id=dataset.id, row=rows[0], value=None)
        config = self._config(
            "https://api.example.com/v1/answer",
            method="POST",
            output_type="object",
            body={"question": "life"},
        )

        with (
            patch(
                "tfc.utils.ssrf_guard._resolve_pinned_ip",
                return_value="203.0.113.10",
            ),
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            open_pool.return_value.request.return_value = _upstream(
                200, b'{"answer": 42}', {"Content-Type": "application/json"}
            )
            result = AddApiColumnView()._make_api_call(cell, config)

        assert result == ({"answer": 42}, {"response_status": 200})
        request = open_pool.return_value.request.call_args
        assert request.args == ("POST", "/v1/answer")
        assert json.loads(request.kwargs["body"]) == {"question": "life"}
        assert request.kwargs["headers"]["Content-Type"] == "application/json"

    def test_redirect_to_internal_address_is_not_followed(self):
        dataset, _, _ = self.create_test_dataset(num_rows=1)
        column = self._api_column(dataset)

        with (
            patch(
                "tfc.utils.ssrf_guard._resolve_pinned_ip",
                return_value="203.0.113.10",
            ) as resolve,
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            open_pool.return_value.request.return_value = _upstream(
                302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
            )
            cells = self._run_cells(
                dataset, column, self._config("https://api.example.com/start")
            )

        resolve.assert_called_once_with("api.example.com")
        open_pool.assert_called_once()
        open_pool.return_value.request.assert_called_once()
        assert cells[0].value == redirect_message(302)
        assert json.loads(cells[0].value_infos) == {"response_status": 302}

    @patch("model_hub.views.dynamic_columns.add_api_column_async.delay")
    def test_other_organization_secret_reads_as_missing_at_save(self, mock_task):
        dataset, _, _ = self.create_test_dataset()
        own = SecretModel.objects.create(
            name="Own key", key="own-value", organization=self.organization
        )
        other = self._other_organization_secret()
        url = "https://api.example.com/data"

        missing = self._save(
            dataset,
            "API missing",
            self._config(url, headers=self._secret_header(uuid.uuid4())),
        )
        other_org = self._save(
            dataset,
            "API other",
            self._config(url, params=self._secret_header(other.id)),
        )

        assert missing.status_code == status.HTTP_400_BAD_REQUEST
        assert other_org.status_code == status.HTTP_400_BAD_REQUEST
        assert missing.json() == other_org.json()
        assert SECRET_NOT_FOUND_MESSAGE in json.dumps(other_org.json())
        mock_task.assert_not_called()

        own_org = self._save(
            dataset,
            "API own",
            self._config(url, headers=self._secret_header(own.id)),
        )
        assert own_org.status_code == status.HTTP_200_OK
        mock_task.assert_called_once()

    def test_other_organization_secret_reads_as_missing_at_run_time(self):
        dataset, _, rows = self.create_test_dataset(num_rows=1)
        cell = Cell(dataset_id=dataset.id, row=rows[0], value=None)
        own = SecretModel.objects.create(
            name="Own key", key="own-value", organization=self.organization
        )
        other = self._other_organization_secret()
        url = "https://api.example.com/data"
        # A worker runs with no workspace bound; only the dataset scope applies.
        clear_workspace_context()

        with (
            patch(
                "tfc.utils.ssrf_guard._resolve_pinned_ip",
                return_value="203.0.113.10",
            ),
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            open_pool.return_value.request.side_effect = lambda *a, **k: _upstream(
                200, b"ok"
            )
            view = AddApiColumnView()
            results = {
                name: view._make_api_call(
                    cell, self._config(url, headers=self._secret_header(secret_id))
                )
                for name, secret_id in [
                    ("missing", uuid.uuid4()),
                    ("other", other.id),
                    ("own", own.id),
                ]
            }

        assert results["missing"] == (
            SECRET_NOT_FOUND_MESSAGE,
            _cell_error(SECRET_NOT_FOUND_MESSAGE, "secret_unavailable"),
        )
        assert results["other"] == results["missing"]
        assert results["own"] == ("ok", {"response_status": 200})
        request = open_pool.return_value.request
        assert request.call_count == 1
        assert request.call_args.kwargs["headers"]["X-Api-Key"] == "own-value"

    @patch("model_hub.views.dynamic_columns.add_api_column_async.delay")
    def test_rerun_with_internal_address_is_refused(self, mock_task):
        dataset, columns, _ = self.create_test_dataset()
        column = columns[0]
        column.source = SourceChoices.API_CALL.value
        column.metadata = self._config("http://169.254.169.254/latest/meta-data/")
        column.save(update_fields=["source", "metadata"])
        url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})

        response = self.client.post(
            url, data={"operation_type": "api_call"}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert ADDRESS_REFUSED_MESSAGE in json.dumps(response.json())
        mock_task.assert_not_called()

    @patch("model_hub.views.dynamic_columns.close_old_connections")
    def test_preview_with_internal_address_is_refused(self, mock_close_conn):
        dataset, _, _ = self.create_test_dataset()
        url = reverse(
            "preview-dataset-operation",
            kwargs={"dataset_id": str(dataset.id), "operation_type": "api_call"},
        )

        with patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool:
            response = self.client.post(
                url,
                data={"config": self._config("http://10.0.0.5/internal")},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert ADDRESS_REFUSED_MESSAGE in json.dumps(response.json())
        open_pool.assert_not_called()

    @patch("model_hub.views.dynamic_columns.conditional_column_async.delay")
    def test_conditional_branch_with_internal_address_is_refused(self, mock_task):
        dataset, _, _ = self.create_test_dataset()
        url = reverse("conditional-column", kwargs={"dataset_id": str(dataset.id)})
        branch_config = {"config": self._config("http://127.0.0.1:8000/")}

        response = self.client.post(
            url,
            data={
                "new_column_name": "Conditional API",
                "config": [
                    {
                        "branch_type": "else",
                        "condition": "",
                        "branch_node_config": {
                            "type": "api_call",
                            "config": branch_config,
                        },
                    }
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert ADDRESS_REFUSED_MESSAGE in json.dumps(response.json())
        mock_task.assert_not_called()

    def test_unresolved_host_has_its_own_message(self):
        dataset, _, rows = self.create_test_dataset(num_rows=1)
        cell = Cell(dataset_id=dataset.id, row=rows[0], value=None)

        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo",
                side_effect=socket.gaierror("Name or service not known"),
            ),
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            result = AddApiColumnView()._make_api_call(
                cell, self._config("https://missing.example.com/data")
            )

        assert result == (
            HOST_NOT_RESOLVED_MESSAGE,
            _cell_error(HOST_NOT_RESOLVED_MESSAGE, "host_not_resolved"),
        )
        open_pool.assert_not_called()

    @patch("model_hub.views.dynamic_columns.add_api_column_async.delay")
    def test_url_with_a_user_name_is_refused(self, mock_task):
        dataset, _, rows = self.create_test_dataset(num_rows=1)
        cell = Cell(dataset_id=dataset.id, row=rows[0], value=None)
        config = self._config("https://someone@api.example.com/data")

        response = self._save(dataset, "API", config)
        with (
            patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve,
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            result = AddApiColumnView()._make_api_call(cell, config)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert URL_CREDENTIALS_MESSAGE in json.dumps(response.json())
        mock_task.assert_not_called()
        assert result == (
            URL_CREDENTIALS_MESSAGE,
            _cell_error(URL_CREDENTIALS_MESSAGE, "url_credentials"),
        )
        resolve.assert_not_called()
        open_pool.assert_not_called()

    def test_http_error_status_fails_cell_with_readable_error_and_no_traceback(self):
        dataset, _, rows = self.create_test_dataset(num_rows=1)
        column = self._api_column(dataset)
        cell = Cell(dataset_id=dataset.id, row=rows[0], value=None)
        config = self._config("https://api.example.com/data")
        bad_gateway = Mock(status_code=502, reason="Bad Gateway")
        expected_msg = "API request failed with status 502 (Bad Gateway)."

        with (
            patch(
                "model_hub.views.dynamic_columns.send_api_request",
                return_value=bad_gateway,
            ),
            patch(
                "model_hub.views.develop_dataset.send_api_request",
                return_value=bad_gateway,
            ),
            patch("model_hub.views.dynamic_columns.logger.exception") as dc_exc,
            patch("model_hub.views.develop_dataset.logger.exception") as dd_exc,
        ):
            dc_res = AddApiColumnView()._make_api_call(cell, config, dataset=dataset)
            dd_res = develop_dataset_views.AddApiColumnView()._make_api_call(
                cell, config, dataset=dataset
            )
            cells = self._run_cells(dataset, column, config)

        expected_infos = {
            "reason": expected_msg,
            "error_code": "http_error",
            "response_status": 502,
        }
        assert dc_res == (expected_msg, expected_infos)
        assert dd_res == (expected_msg, expected_infos)
        dc_exc.assert_not_called()
        dd_exc.assert_not_called()
        assert [c.value for c in cells] == [None]
        assert [c.status for c in cells] == [CellStatus.ERROR.value]
        assert json.loads(cells[0].value_infos) == expected_infos

    def test_missing_secret_fails_the_cell_at_run_time(self):
        dataset, _, rows = self.create_test_dataset(num_rows=2)
        column = self._api_column(dataset)
        other = self._other_organization_secret()
        config = self._config(
            "https://api.example.com/data", headers=self._secret_header(other.id)
        )
        clear_workspace_context()

        with patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool:
            cells = self._run_cells(dataset, column, config)

        open_pool.assert_not_called()
        assert [cell.value for cell in cells] == [None] * len(rows)
        assert [cell.status for cell in cells] == [CellStatus.ERROR.value] * len(rows)
        missing = _cell_error(SECRET_NOT_FOUND_MESSAGE, "secret_unavailable")
        assert all(json.loads(cell.value_infos) == missing for cell in cells)

    # The older copies in develop_dataset register activities under the same
    # names, so a worker may run them instead of the dynamic_columns ones.

    def test_older_copy_refuses_internal_addresses_at_run_time(self):
        dataset, _, rows = self.create_test_dataset(num_rows=1)
        cell = Cell(dataset_id=dataset.id, row=rows[0], value=None)
        view = develop_dataset_views.AddApiColumnView()
        targets = [*self.internal_urls, "https://internal.example.com/data"]

        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_getaddrinfo
            ) as resolve,
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            results = [
                view._make_api_call(cell, self._config(target)) for target in targets
            ]

        assert resolve.called
        open_pool.assert_not_called()
        refused = _cell_error(ADDRESS_REFUSED_MESSAGE, "address_refused")
        assert results == [(ADDRESS_REFUSED_MESSAGE, refused)] * len(targets)

    def test_older_copy_reads_other_organization_secret_as_missing(self):
        dataset, _, rows = self.create_test_dataset(num_rows=1)
        cell = Cell(dataset_id=dataset.id, row=rows[0], value=None)
        own = SecretModel.objects.create(
            name="Own key", key="own-value", organization=self.organization
        )
        other = self._other_organization_secret()
        url = "https://api.example.com/data"
        clear_workspace_context()

        with (
            patch(
                "tfc.utils.ssrf_guard._resolve_pinned_ip",
                return_value="203.0.113.10",
            ),
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            open_pool.return_value.request.side_effect = lambda *a, **k: _upstream(
                200, b"ok"
            )
            view = develop_dataset_views.AddApiColumnView()
            results = {
                name: view._make_api_call(
                    cell, self._config(url, headers=self._secret_header(secret_id))
                )
                for name, secret_id in [
                    ("missing", uuid.uuid4()),
                    ("other", other.id),
                    ("own", own.id),
                ]
            }

        assert results["missing"] == (
            SECRET_NOT_FOUND_MESSAGE,
            _cell_error(SECRET_NOT_FOUND_MESSAGE, "secret_unavailable"),
        )
        assert results["other"] == results["missing"]
        assert results["own"] == ("ok", {"response_status": 200})
        request = open_pool.return_value.request
        assert request.call_count == 1
        assert request.call_args.kwargs["headers"]["X-Api-Key"] == "own-value"

    def test_older_copy_task_fails_each_cell(self):
        dataset, _, rows = self.create_test_dataset(num_rows=2)
        column = self._api_column(dataset)

        with (
            patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_getaddrinfo),
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            cells = self._run_cells(
                dataset,
                column,
                self._config("https://internal.example.com/data"),
                older_copy=True,
            )

        open_pool.assert_not_called()
        assert [cell.value for cell in cells] == [None] * len(rows)
        assert [cell.status for cell in cells] == [CellStatus.ERROR.value] * len(rows)
        refused = _cell_error(ADDRESS_REFUSED_MESSAGE, "address_refused")
        assert all(json.loads(cell.value_infos) == refused for cell in cells)

    def test_vector_db_key_comes_only_from_the_dataset_scope(self):
        dataset, _, _ = self.create_test_dataset()
        own = SecretModel.objects.create(
            name="Own key", key="own-value", organization=self.organization
        )
        other = self._other_organization_secret()
        # A worker runs with no workspace bound; only the dataset scope applies.
        clear_workspace_context()
        views = (AddVectorDBColumnView, develop_dataset_views.AddVectorDBColumnView)

        for view in views:
            with self.subTest(view=view.__module__):
                assert view._secret_key(own.id, dataset) == "own-value"
                with pytest.raises(SecretModel.DoesNotExist):
                    view._secret_key(other.id, dataset)
                with pytest.raises(SecretModel.DoesNotExist):
                    view._secret_key(own.id, None)

    def _second_workspace(self):
        return Workspace.objects.create(
            name="Second Workspace",
            organization=self.organization,
            is_default=False,
            created_by=self.user,
        )

    def _secret_in(self, name, workspace):
        secret = SecretModel.no_workspace_objects.create(
            name=name,
            key=f"{name}-value",
            organization=self.organization,
            workspace=workspace,
        )
        if workspace is None:
            # Saving with a bound workspace fills it in; set it back to none.
            SecretModel.no_workspace_objects.filter(id=secret.id).update(workspace=None)
        return secret

    def _dataset_in(self, name, workspace):
        dataset, _, _ = self.create_test_dataset(name=name, num_rows=1)
        Dataset.no_workspace_objects.filter(id=dataset.id).update(workspace=workspace)
        return Dataset.no_workspace_objects.get(id=dataset.id)

    def test_secret_scope_follows_the_dataset_workspace(self):
        """A dataset in the default workspace, or with no workspace, sees the
        default workspace's secrets and those with no workspace; a dataset in
        another workspace sees only that workspace's. The lookup runs with no
        workspace bound, as in a worker."""
        second = self._second_workspace()
        secrets = [
            self._secret_in("default", self.workspace),
            self._secret_in("second", second),
            self._secret_in("shared", None),
        ]
        expected = {
            "Default": {"default-value", "shared-value"},
            "Second": {"second-value"},
            "No workspace": {"default-value", "shared-value"},
        }
        datasets = [
            self._dataset_in("Default", self.workspace),
            self._dataset_in("Second", second),
            self._dataset_in("No workspace", None),
        ]
        clear_workspace_context()

        for dataset in datasets:
            with self.subTest(dataset=dataset.name):
                found = set()
                for secret in secrets:
                    try:
                        found.add(resolve_secret_value(secret.id, dataset))
                    except ApiColumnError as exc:
                        assert str(exc) == SECRET_NOT_FOUND_MESSAGE
                assert found == expected[dataset.name]

    def test_dataset_without_a_workspace_sees_no_other_workspace_secret(self):
        """A dataset with no workspace sees neither a secret of another
        workspace of its organization nor one of another organization's
        default workspace; both read like a missing secret."""
        second = self._second_workspace()
        hidden = [
            self._secret_in("second", second),
            self._other_organization_secret(),
        ]
        dataset = self._dataset_in("No workspace", None)
        clear_workspace_context()

        for secret in hidden:
            with self.subTest(secret=secret.name):
                with pytest.raises(ApiColumnError) as missing:
                    resolve_secret_value(secret.id, dataset)
                assert str(missing.value) == SECRET_NOT_FOUND_MESSAGE
                config = self._config(
                    "https://api.example.com/data",
                    headers=self._secret_header(secret.id),
                )
                assert api_config_error(config, dataset) == SECRET_NOT_FOUND_MESSAGE

    def test_other_workspace_secret_reads_as_missing_at_run_time(self):
        second = self._second_workspace()
        other = self._secret_in("second", second)
        dataset = self._dataset_in("Default", self.workspace)
        column = self._api_column(dataset)
        config = self._config(
            "https://api.example.com/data", headers=self._secret_header(other.id)
        )
        clear_workspace_context()

        with patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool:
            cells = self._run_cells(dataset, column, config)

        open_pool.assert_not_called()
        assert [cell.status for cell in cells] == [CellStatus.ERROR.value]
        assert json.loads(cells[0].value_infos) == {
            "reason": SECRET_NOT_FOUND_MESSAGE,
            "error_code": "secret_unavailable",
        }

    @staticmethod
    def _variable(column):
        return "{{" + str(column.id) + "}}"

    def _templated_urls(self, column):
        """URLs whose address, or part of it, comes from ``column`` per row."""
        variable = self._variable(column)
        return [
            variable,
            f"{variable}/v1/items",
            f"https://{variable}/v1/items",
            "https://{{" + str(column.id) + "[0]}}/v1/items",
            f"https://api.example.com/{variable}",
        ]

    @patch("model_hub.views.dynamic_columns.add_api_column_async.delay")
    @patch("tfc.utils.ssrf_guard.socket.getaddrinfo")
    def test_url_with_a_column_variable_is_saved(self, resolve, mock_task):
        dataset, columns, _ = self.create_test_dataset()
        targets = self._templated_urls(columns[0])

        for index, target in enumerate(targets):
            with self.subTest(target=target):
                response = self._save(dataset, f"API {index}", self._config(target))
                assert response.status_code == status.HTTP_200_OK

        resolve.assert_not_called()
        assert mock_task.call_count == len(targets)

    def test_literal_part_of_a_url_with_a_variable_is_still_checked(self):
        cases = [
            ("http://10.0.0.5/{{x}}", ADDRESS_REFUSED_MESSAGE),
            ("http://metadata.google.internal/{{x}}", ADDRESS_REFUSED_MESSAGE),
            ("https://someone@{{x}}/data", URL_CREDENTIALS_MESSAGE),
            ("ftp://{{x}}/data", INVALID_URL_MESSAGE),
            ("api.example.com/{{x}}", INVALID_URL_MESSAGE),
            ("https://api.example.com/{{x}}", None),
            ("https://{{x}}.example.com/data", None),
        ]

        for target, message in cases:
            with self.subTest(target=target):
                assert api_url_error(target) == message

    @patch("model_hub.views.dynamic_columns.add_api_column_async.delay")
    def test_rerun_with_a_column_variable_url_is_queued(self, mock_task):
        dataset, columns, _ = self.create_test_dataset()
        column = self._api_column(dataset)
        url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})
        targets = self._templated_urls(columns[0])

        for target in targets:
            with self.subTest(target=target):
                column.metadata = self._config(target)
                column.save(update_fields=["metadata"])
                response = self.client.post(
                    url, data={"operation_type": "api_call"}, format="json"
                )
                assert response.status_code == status.HTTP_200_OK

        assert mock_task.call_count == len(targets)

    @patch("model_hub.views.dynamic_columns.close_old_connections")
    def test_preview_with_a_column_variable_url_calls_the_row_address(
        self, mock_close_conn
    ):
        dataset, columns, _ = self.create_test_dataset(num_rows=1)
        Cell.objects.filter(column=columns[0]).update(value="https://api.example.com")
        url = reverse(
            "preview-dataset-operation",
            kwargs={"dataset_id": str(dataset.id), "operation_type": "api_call"},
        )
        target = f"{self._variable(columns[0])}/v1/items"

        with (
            patch(
                "tfc.utils.ssrf_guard._resolve_pinned_ip",
                return_value="203.0.113.10",
            ) as resolve,
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            open_pool.return_value.request.return_value = _upstream(200, b"ok")
            response = self.client.post(
                url, data={"config": self._config(target)}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK
        resolve.assert_called_once_with("api.example.com")
        request = open_pool.return_value.request.call_args
        assert request.args == ("GET", "/v1/items")

    def test_column_variable_url_is_checked_after_substitution(self):
        """A URL whose address comes from a column is saved, and each row's
        request is refused once the cell's internal address is filled in."""
        dataset, columns, rows = self.create_test_dataset(num_rows=2)
        Cell.objects.filter(column=columns[0]).update(
            value="https://internal.example.com"
        )
        column = self._api_column(dataset)
        config = self._config(f"{self._variable(columns[0])}/v1/items")
        assert api_config_error(config, dataset) is None
        clear_workspace_context()

        with (
            patch(
                "tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_getaddrinfo
            ) as resolve,
            patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        ):
            cells = self._run_cells(dataset, column, config)

        resolve.assert_any_call("internal.example.com", None)
        open_pool.assert_not_called()
        assert [cell.status for cell in cells] == [CellStatus.ERROR.value] * len(rows)
        assert all(
            json.loads(cell.value_infos)
            == {"reason": ADDRESS_REFUSED_MESSAGE, "error_code": "address_refused"}
            for cell in cells
        )


# =============================================================================
# Vector-DB column: outbound address
# =============================================================================
@pytest.mark.django_db
class TestVectorDbOutbound(DynamicColumnsBaseTestCase):
    """Qdrant and Weaviate columns are refused at save, rerun, preview and when
    a row runs, with no embedding call, lookup or vendor client. The query
    helpers for these clients connect only to public addresses. The vendor
    clients are patched, so no client is made and no connection is opened."""

    internal_urls = [
        "http://169.254.169.254:6333",
        "https://metadata.google.internal",
        "http://127.0.0.1:6333",
    ]
    # URLs a vendor client's parser could split at another place than the
    # check's: a literal backslash, and a control character inside the host.
    split_urls = [
        "https://public.example\\127.0.0.1/",
        "https://public\x01.example:6333",
        "http://public.example//127.0.0.1:6333/",
        "http://public.example/.//127.0.0.1/",
    ]
    # The older copies in develop_dataset may also run in a worker.
    views = (AddVectorDBColumnView, develop_dataset_views.AddVectorDBColumnView)

    def _secret(self):
        return SecretModel.objects.create(
            name="Vector key", key="vector-value", organization=self.organization
        )

    def _config(self, sub_type, url, secret_id):
        return {
            "sub_type": sub_type,
            "url": url,
            "api_key": str(secret_id),
            "collection_name": "docs",
            "top_k": 2,
        }

    def _query(self, view, sub_type, config, dataset):
        if sub_type == "qdrant":
            return view._query_qdrant([0.1, 0.2], config, dataset)
        return view._query_weaviate(
            [0.1, 0.2], "question", config, self.organization.id, dataset=dataset
        )

    @staticmethod
    def _address_error(sub_type, url):
        """The address check a Qdrant or Weaviate client URL gets; a Weaviate
        cluster may be a bare host name."""
        if sub_type == "weaviate":
            url = weaviate_cluster_url(url)
        return url_address_error(url)

    def test_vector_db_config_error_refuses_qdrant_and_weaviate(self):
        target = "https://vectors.example.com:6333"

        with patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve:
            for sub_type in ("qdrant", "weaviate"):
                with self.subTest(sub_type=sub_type):
                    config = {"sub_type": sub_type, "url": target}
                    message = vector_db_config_error(config)
                    assert message == VECTOR_DB_UNAVAILABLE_MESSAGE
            pinecone = {"sub_type": "pinecone", "index_name": "docs"}
            assert vector_db_config_error(pinecone) is None

        resolve.assert_not_called()

    def test_query_vector_db_refuses_qdrant_and_weaviate_before_any_call(self):
        dataset, _, _ = self.create_test_dataset(num_rows=1)
        secret = self._secret()

        for view_class in self.views:
            module = view_class.__module__
            for sub_type in ("qdrant", "weaviate"):
                config = {
                    **self._config(
                        sub_type, "https://vectors.example.com:6333", secret.id
                    ),
                    "embedding_config": {"type": "openai"},
                }
                with (
                    self.subTest(view=module, sub_type=sub_type),
                    patch("model_hub.views.dynamic_columns.require_serving") as serve,
                    patch(f"{module}.model_manager") as manager,
                    patch.object(
                        view_class,
                        "_get_api_key_for_provider",
                        return_value="embedding-key",
                    ) as api_key,
                    patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve,
                    patch("tfc.utils.lazy_extras.load_extra") as load_extra,
                ):
                    with pytest.raises(ValueError) as refused:
                        view_class()._query_vector_db(
                            "question", config, self.organization.id, dataset=dataset
                        )

                    assert str(refused.value) == VECTOR_DB_UNAVAILABLE_MESSAGE
                    serve.assert_not_called()
                    api_key.assert_not_called()
                    manager.get_embeddings.assert_not_called()
                    resolve.assert_not_called()
                    load_extra.assert_not_called()

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_create_refuses_a_qdrant_column_and_starts_no_task(self, mock_task):
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("add_vector_db_column", kwargs={"dataset_id": str(dataset.id)})
        config = self._config(
            "qdrant", "https://vectors.example.com:6333", self._secret().id
        )

        with (
            patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve,
            patch("model_hub.views.dynamic_columns.model_manager") as manager,
            patch("tfc.utils.lazy_extras.load_extra") as load_extra,
        ):
            response = self.client.post(
                url,
                data={
                    "column_id": str(columns[0].id),
                    "new_column_name": "Qdrant",
                    **config,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert VECTOR_DB_UNAVAILABLE_MESSAGE in json.dumps(response.json())
        mock_task.assert_not_called()
        resolve.assert_not_called()
        manager.get_embeddings.assert_not_called()
        load_extra.assert_not_called()
        assert not Column.objects.filter(
            dataset=dataset, source=SourceChoices.VECTOR_DB.value
        ).exists()

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_internal_addresses_are_refused_at_save(self, mock_task):
        dataset, columns, _ = self.create_test_dataset()
        secret = self._secret()
        url = reverse("add_vector_db_column", kwargs={"dataset_id": str(dataset.id)})

        with (
            patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve,
            patch("model_hub.views.dynamic_columns.model_manager") as manager,
            patch("tfc.utils.lazy_extras.load_extra") as load_extra,
        ):
            for sub_type in ("qdrant", "weaviate"):
                for index, target in enumerate(self.internal_urls):
                    with self.subTest(sub_type=sub_type, target=target):
                        assert url_address_error(target) == ADDRESS_REFUSED_MESSAGE
                        response = self.client.post(
                            url,
                            data={
                                "column_id": str(columns[0].id),
                                "new_column_name": f"{sub_type} {index}",
                                **self._config(sub_type, target, secret.id),
                            },
                            format="json",
                        )
                        assert response.status_code == status.HTTP_400_BAD_REQUEST
                        body = json.dumps(response.json())
                        assert VECTOR_DB_UNAVAILABLE_MESSAGE in body

        resolve.assert_not_called()
        manager.get_embeddings.assert_not_called()
        load_extra.assert_not_called()
        mock_task.assert_not_called()
        assert not Column.objects.filter(
            dataset=dataset, source=SourceChoices.VECTOR_DB.value
        ).exists()

    def test_url_must_be_http_without_credentials(self):
        cases = [
            # A bare host is a Weaviate cluster form only (see the next test).
            ("qdrant", "vectors.example.com", INVALID_URL_MESSAGE),
            ("weaviate", "ftp://my-cluster.example.com", INVALID_URL_MESSAGE),
            ("qdrant", "ftp://vectors.example.com", INVALID_URL_MESSAGE),
            ("qdrant", "https://someone@vectors.example.com", URL_CREDENTIALS_MESSAGE),
        ]

        for sub_type, target, message in cases:
            with self.subTest(target=target):
                assert self._address_error(sub_type, target) == message

    def test_bare_weaviate_host_is_checked_as_https(self):
        """A Weaviate cluster saved as a bare host name is checked as an https
        URL; a bare Qdrant host is not a URL."""
        cases = [
            ("my-cluster.example.com", None),
            (" my-cluster.example.com/ ", None),
            ("127.0.0.1", ADDRESS_REFUSED_MESSAGE),
            ("metadata.google.internal", ADDRESS_REFUSED_MESSAGE),
            ("someone@my-cluster.example.com", URL_CREDENTIALS_MESSAGE),
            ("", INVALID_URL_MESSAGE),
        ]

        with patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve:
            for target, message in cases:
                with self.subTest(target=target):
                    assert self._address_error("weaviate", target) == message
            qdrant_error = self._address_error("qdrant", "my-cluster.example.com")
            assert qdrant_error == INVALID_URL_MESSAGE

        resolve.assert_not_called()

    def test_bare_weaviate_host_resolving_to_internal_address_is_refused(self):
        dataset, _, _ = self.create_test_dataset(num_rows=1)
        config = self._config("weaviate", "internal.example.com", self._secret().id)

        for view_class in self.views:
            with (
                self.subTest(view=view_class.__module__),
                patch(
                    "tfc.utils.ssrf_guard.socket.getaddrinfo",
                    side_effect=_getaddrinfo,
                ) as resolve,
                patch("tfc.utils.lazy_extras.load_extra") as load_extra,
            ):
                with pytest.raises(ApiColumnError) as refused:
                    self._query(view_class(), "weaviate", config, dataset)

                assert str(refused.value) == ADDRESS_REFUSED_MESSAGE
                resolve.assert_called_once_with("internal.example.com", None)
                load_extra.return_value.connect_to_wcs.assert_not_called()

    def test_weaviate_grpc_host_is_checked(self):
        """The Weaviate client also connects to a gRPC host it derives from the
        cluster host. It is refused when it resolves to an internal address and
        passes when it does not resolve (another client version may derive a
        different name)."""
        dataset, _, _ = self.create_test_dataset(num_rows=1)
        config = self._config(
            "weaviate", "https://vectors.example.com", self._secret().id
        )
        cases = [
            (SsrfBlocked("internal address"), ADDRESS_REFUSED_MESSAGE),
            (HostNotResolved("no address"), None),
        ]

        for view_class in self.views:
            for grpc_answer, message in cases:

                def resolve_host(host, grpc_answer=grpc_answer):
                    if host == "grpc-vectors.example.com":
                        raise grpc_answer
                    return "203.0.113.10"

                with (
                    self.subTest(
                        view=view_class.__module__,
                        grpc_answer=type(grpc_answer).__name__,
                    ),
                    patch(
                        "tfc.utils.ssrf_guard._resolve_pinned_ip",
                        side_effect=resolve_host,
                    ) as resolve,
                    patch("tfc.utils.lazy_extras.load_extra") as load_extra,
                ):
                    connect = load_extra.return_value.connect_to_wcs
                    if message:
                        with pytest.raises(ApiColumnError) as refused:
                            self._query(view_class(), "weaviate", config, dataset)
                        assert str(refused.value) == message
                        connect.assert_not_called()
                    else:
                        self._query(view_class(), "weaviate", config, dataset)
                        connect.assert_called_once()
                        cluster_url = connect.call_args.kwargs["cluster_url"]
                        assert cluster_url == "https://vectors.example.com"

                    assert [entry.args for entry in resolve.call_args_list] == [
                        ("vectors.example.com",),
                        ("grpc-vectors.example.com",),
                    ]

    def test_lookup_past_its_deadline_fails_with_the_unresolved_message(self):
        with patch("tfc.utils.ssrf_guard._resolve_pinned_ip") as resolve:
            with pytest.raises(ApiColumnError) as unresolved:
                check_client_address(
                    "https://vectors.example.com:6333",
                    deadline=time.monotonic() - 1,
                )

        assert str(unresolved.value) == HOST_NOT_RESOLVED_MESSAGE
        resolve.assert_not_called()

    def test_client_gets_the_checked_url(self):
        dataset, _, _ = self.create_test_dataset(num_rows=1)
        config = self._config(
            "qdrant", "  https://vectors.example.com:6333 ", self._secret().id
        )

        for view_class in self.views:
            with (
                self.subTest(view=view_class.__module__),
                patch(
                    "tfc.utils.ssrf_guard._resolve_pinned_ip",
                    return_value="203.0.113.10",
                ),
                patch("tfc.utils.lazy_extras.load_extra") as load_extra,
            ):
                vendor = load_extra.return_value
                vendor.QdrantClient.return_value.search.return_value = []
                self._query(view_class(), "qdrant", config, dataset)

                vendor.QdrantClient.assert_called_once_with(
                    url="https://vectors.example.com:6333", api_key="vector-value"
                )

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_rerun_with_internal_address_is_refused(self, mock_task):
        dataset, columns, _ = self.create_test_dataset()
        column = columns[0]
        column.source = SourceChoices.VECTOR_DB.value
        column.metadata = {
            **self._config("qdrant", "http://127.0.0.1:6333", uuid.uuid4()),
            "column_id": str(columns[1].id),
        }
        column.save(update_fields=["source", "metadata"])
        url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})

        with (
            patch("model_hub.views.dynamic_columns.model_manager") as manager,
            patch("tfc.utils.lazy_extras.load_extra") as load_extra,
        ):
            response = self.client.post(
                url, data={"operation_type": "vector_db"}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert VECTOR_DB_UNAVAILABLE_MESSAGE in json.dumps(response.json())
        mock_task.assert_not_called()
        manager.get_embeddings.assert_not_called()
        load_extra.assert_not_called()

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_rerun_refuses_nested_provider_without_changing_cells(self, mock_task):
        dataset, (source, alternate), (row,) = self.create_test_dataset(num_rows=1)
        metadata = {
            "source_column_id": str(source.id),
            "vector_db_config": self._config(
                "qdrant", "https://vectors.example.com", uuid.uuid4()
            ),
            "concurrency": 1,
        }
        column = Column.objects.create(
            dataset=dataset,
            name="Retrieval",
            data_type=DataTypeChoices.ARRAY.value,
            source=SourceChoices.VECTOR_DB.value,
            metadata=metadata,
            status=StatusType.COMPLETED.value,
        )
        cell = Cell.objects.create(
            dataset=dataset, column=column, row=row, value="kept"
        )
        url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})
        changes = {
            "column_id": str(alternate.id),
            "embedding_config": {"type": "openai"},
        }

        for config in (changes, {}):
            with self.subTest(config=config):
                data = {"operation_type": "vector_db", "config": config}
                response = self.client.post(url, data, format="json")
                assert response.status_code == status.HTTP_400_BAD_REQUEST
                assert VECTOR_DB_UNAVAILABLE_MESSAGE in json.dumps(response.json())
                mock_task.assert_not_called()
                column.refresh_from_db()
                assert column.metadata == metadata
                assert column.status == StatusType.COMPLETED.value
                cell.refresh_from_db()
                assert cell.value == "kept"
                assert cell.status == CellStatus.PASS.value

    def test_preview_with_internal_address_is_refused(self):
        dataset, columns, _ = self.create_test_dataset()
        url = reverse(
            "preview-dataset-operation",
            kwargs={"dataset_id": str(dataset.id), "operation_type": "vector_db"},
        )
        config = self._config("weaviate", "http://169.254.169.254", uuid.uuid4())

        with (
            patch("model_hub.views.dynamic_columns.model_manager") as manager,
            patch("tfc.utils.lazy_extras.load_extra") as load_extra,
        ):
            response = self.client.post(
                url,
                data={"column_id": str(columns[0].id), "config": config},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert VECTOR_DB_UNAVAILABLE_MESSAGE in json.dumps(response.json())
        manager.get_embeddings.assert_not_called()
        load_extra.assert_not_called()

    @patch("model_hub.views.dynamic_columns.conditional_column_async.delay")
    def test_conditional_retrieval_branch_with_internal_address_is_refused(
        self, mock_task
    ):
        dataset, columns, _ = self.create_test_dataset()
        url = reverse("conditional-column", kwargs={"dataset_id": str(dataset.id)})
        branch_config = {
            **self._config("qdrant", "http://127.0.0.1:6333", uuid.uuid4()),
            "column_id": str(columns[0].id),
        }

        with (
            patch("model_hub.views.dynamic_columns.model_manager") as manager,
            patch("tfc.utils.lazy_extras.load_extra") as load_extra,
        ):
            response = self.client.post(
                url,
                data={
                    "new_column_name": "Conditional retrieval",
                    "config": [
                        {
                            "branch_type": "else",
                            "condition": "",
                            "branch_node_config": {
                                "type": "retrieval",
                                "config": branch_config,
                            },
                        }
                    ],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert VECTOR_DB_UNAVAILABLE_MESSAGE in json.dumps(response.json())
        mock_task.assert_not_called()
        manager.get_embeddings.assert_not_called()
        load_extra.assert_not_called()

    def _retrieval_branches(self, url, column_id):
        branch_config = {
            **self._config("weaviate", url, uuid.uuid4()),
            "column_id": str(column_id),
        }
        return [
            {
                "branch_type": "else",
                "condition": "",
                "branch_node_config": {"type": "retrieval", "config": branch_config},
            }
        ]

    @patch("model_hub.views.dynamic_columns.conditional_column_async.delay")
    def test_conditional_rerun_with_internal_retrieval_branch_is_refused(
        self, mock_task
    ):
        dataset, columns, _ = self.create_test_dataset()
        column = columns[0]
        column.source = SourceChoices.CONDITIONAL.value
        column.metadata = {
            "config": self._retrieval_branches("http://127.0.0.1", columns[1].id),
            "concurrency": 1,
        }
        column.save(update_fields=["source", "metadata"])
        url = reverse("rerun-operation", kwargs={"column_id": str(column.id)})

        with (
            patch("model_hub.views.dynamic_columns.model_manager") as manager,
            patch("tfc.utils.lazy_extras.load_extra") as load_extra,
        ):
            response = self.client.post(
                url, data={"operation_type": "conditional"}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert VECTOR_DB_UNAVAILABLE_MESSAGE in json.dumps(response.json())
        mock_task.assert_not_called()
        manager.get_embeddings.assert_not_called()
        load_extra.assert_not_called()

    def test_conditional_rerun_stores_retrieval_refusal_for_each_row(self):
        dataset, (source,), rows = self.create_test_dataset(num_columns=1, num_rows=2)
        branches = self._retrieval_branches("https://vectors.example.com", source.id)
        column = Column.objects.create(
            dataset=dataset,
            name="Conditional retrieval",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.CONDITIONAL.value,
            metadata={"config": branches, "concurrency": 1},
        )
        Cell.objects.create(dataset=dataset, column=column, row=rows[0], value="stale")
        assert not Cell.objects.filter(column=column, row=rows[1]).exists()

        with (
            patch("model_hub.views.dynamic_columns.ThreadPoolExecutor") as pool,
            patch("model_hub.views.dynamic_columns.require_serving") as serve,
            patch("model_hub.views.dynamic_columns.model_manager") as manager,
            patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve,
            patch("tfc.utils.lazy_extras.load_extra") as load_extra,
        ):
            pool.return_value.__enter__.return_value.submit.side_effect = _submit_inline
            conditional_column_async._original_func(
                branches, dataset.id, 1, column.id, is_rerun=True
            )

        expected_info = {"reason": VECTOR_DB_UNAVAILABLE_MESSAGE}
        for row in rows:
            cell = Cell.objects.get(column=column, row=row)
            assert cell.value is None
            assert cell.status == CellStatus.ERROR.value
            assert json.loads(cell.value_infos) == expected_info
        serve.assert_not_called()
        manager.get_embeddings.assert_not_called()
        resolve.assert_not_called()
        load_extra.assert_not_called()

    def test_conditional_rerun_stores_retrieval_result_for_new_cell(self):
        dataset, (source,), rows = self.create_test_dataset(num_columns=1, num_rows=2)
        branches = self._retrieval_branches("https://vectors.example.com", source.id)
        column = Column.objects.create(
            dataset=dataset,
            name="Conditional retrieval",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.CONDITIONAL.value,
            metadata={"config": branches, "concurrency": 1},
        )
        Cell.objects.create(dataset=dataset, column=column, row=rows[0], value="stale")
        assert not Cell.objects.filter(column=column, row=rows[1]).exists()
        hits = ["first match", "second match"]

        with (
            patch("model_hub.views.dynamic_columns.ThreadPoolExecutor") as pool,
            patch.object(
                AddVectorDBColumnView, "_query_vector_db", return_value=hits
            ) as query,
        ):
            pool.return_value.__enter__.return_value.submit.side_effect = _submit_inline
            conditional_column_async._original_func(
                branches, dataset.id, 1, column.id, is_rerun=True
            )

        assert query.call_count == len(rows)
        for row in rows:
            cell = Cell.objects.get(column=column, row=row)
            assert cell.value == str(hits)
            assert cell.status == CellStatus.PASS.value
            assert json.loads(cell.value_infos) == {}
        column.refresh_from_db()
        assert column.status == StatusType.COMPLETED.value

    def test_conditional_preview_with_internal_retrieval_branch_is_refused(self):
        dataset, columns, _ = self.create_test_dataset()
        url = reverse(
            "preview-dataset-operation",
            kwargs={"dataset_id": str(dataset.id), "operation_type": "conditional"},
        )
        branches = self._retrieval_branches("169.254.169.254", columns[0].id)

        with (
            patch("model_hub.views.dynamic_columns.model_manager") as manager,
            patch("tfc.utils.lazy_extras.load_extra") as load_extra,
        ):
            response = self.client.post(url, data={"config": branches}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert VECTOR_DB_UNAVAILABLE_MESSAGE in json.dumps(response.json())
        manager.get_embeddings.assert_not_called()
        load_extra.assert_not_called()

    def test_older_views_refuse_internal_addresses_at_save(self):
        """The develop_dataset copies are not routed; their save paths are
        called directly with a stand-in request."""
        dataset, columns, _ = self.create_test_dataset()
        older = develop_dataset_views
        cases = [
            (
                older.AddVectorDBColumnView,
                "add_vector_db_column_async",
                {
                    **self._config("qdrant", "http://127.0.0.1:6333", uuid.uuid4()),
                    "column_id": str(columns[0].id),
                    "new_column_name": "Older vector",
                },
            ),
            (
                older.ConditionalColumnView,
                "conditional_column_async",
                {
                    "new_column_name": "Older conditional",
                    "config": self._retrieval_branches(
                        "http://169.254.169.254", columns[0].id
                    ),
                },
            ),
        ]

        for view_class, task_name, data in cases:
            request = Mock(data=data, organization=self.organization.id)
            with (
                self.subTest(view=view_class.__name__),
                patch.object(older, task_name) as task,
                patch.object(older, "model_manager") as manager,
                patch("tfc.utils.lazy_extras.load_extra") as load_extra,
            ):
                response = view_class().post(request, str(dataset.id))

                assert response.status_code == status.HTTP_400_BAD_REQUEST
                assert VECTOR_DB_UNAVAILABLE_MESSAGE in str(response.data)
                task.delay.assert_not_called()
                manager.get_embeddings.assert_not_called()
                load_extra.assert_not_called()

        assert not Column.objects.filter(
            dataset=dataset, name__startswith="Older"
        ).exists()

    def test_older_views_refuse_parser_split_urls_at_save(self):
        dataset, columns, _ = self.create_test_dataset()
        older = develop_dataset_views
        target = self.split_urls[0]
        cases = [
            (
                older.AddVectorDBColumnView,
                "add_vector_db_column_async",
                {
                    **self._config("qdrant", target, uuid.uuid4()),
                    "column_id": str(columns[0].id),
                    "new_column_name": "Older vector",
                },
            ),
            (
                older.ConditionalColumnView,
                "conditional_column_async",
                {
                    "new_column_name": "Older conditional",
                    "config": self._retrieval_branches(target, columns[0].id),
                },
            ),
        ]

        for view_class, task_name, data in cases:
            request = Mock(data=data, organization=self.organization.id)
            with (
                self.subTest(view=view_class.__name__),
                patch.object(older, task_name) as task,
                patch.object(older, "model_manager") as manager,
                patch("tfc.utils.lazy_extras.load_extra") as load_extra,
            ):
                response = view_class().post(request, str(dataset.id))

                assert response.status_code == status.HTTP_400_BAD_REQUEST
                assert VECTOR_DB_UNAVAILABLE_MESSAGE in str(response.data)
                task.delay.assert_not_called()
                manager.get_embeddings.assert_not_called()
                load_extra.assert_not_called()

        assert not Column.objects.filter(
            dataset=dataset, name__startswith="Older"
        ).exists()

    def test_name_resolving_to_internal_address_is_refused_before_the_client(self):
        """Covers configs saved before the save-time check, and a public-looking
        name that resolves to a private address (only seen when resolved)."""
        dataset, _, _ = self.create_test_dataset(num_rows=1)
        secret = self._secret()

        for view_class in self.views:
            for sub_type in ("qdrant", "weaviate"):
                config = self._config(
                    sub_type, "https://internal.example.com:6333", secret.id
                )
                with (
                    self.subTest(view=view_class.__module__, sub_type=sub_type),
                    patch(
                        "tfc.utils.ssrf_guard.socket.getaddrinfo",
                        side_effect=_getaddrinfo,
                    ) as resolve,
                    patch("tfc.utils.lazy_extras.load_extra") as load_extra,
                ):
                    with pytest.raises(ApiColumnError) as refused:
                        self._query(view_class(), sub_type, config, dataset)

                    assert str(refused.value) == ADDRESS_REFUSED_MESSAGE
                    resolve.assert_any_call("internal.example.com", None)
                    load_extra.return_value.QdrantClient.assert_not_called()
                    load_extra.return_value.connect_to_wcs.assert_not_called()

    def test_unresolved_host_has_its_own_message(self):
        dataset, _, _ = self.create_test_dataset(num_rows=1)
        secret = self._secret()

        for view_class in self.views:
            for sub_type in ("qdrant", "weaviate"):
                config = self._config(
                    sub_type, "https://missing.example.com:6333", secret.id
                )
                with (
                    self.subTest(view=view_class.__module__, sub_type=sub_type),
                    patch(
                        "tfc.utils.ssrf_guard.socket.getaddrinfo",
                        side_effect=socket.gaierror("Name or service not known"),
                    ),
                    patch("tfc.utils.lazy_extras.load_extra") as load_extra,
                ):
                    with pytest.raises(ApiColumnError) as unresolved:
                        self._query(view_class(), sub_type, config, dataset)

                    assert str(unresolved.value) == HOST_NOT_RESOLVED_MESSAGE
                    load_extra.return_value.QdrantClient.assert_not_called()
                    load_extra.return_value.connect_to_wcs.assert_not_called()

    def test_refusal_fails_the_row_with_the_message(self):
        """A Qdrant or Weaviate row fails with the message as its reason, in
        both copies, before the embedding call and with no vendor client."""
        dataset, (source,), rows = self.create_test_dataset(num_columns=1, num_rows=1)
        config = {
            **self._config(
                "qdrant", "https://internal.example.com:6333", self._secret().id
            ),
            "embedding_config": {"type": "openai"},
        }

        for view_class in self.views:
            module = view_class.__module__
            with (
                self.subTest(view=module),
                patch("model_hub.views.dynamic_columns.require_serving"),
                patch(f"{module}.model_manager") as manager,
                patch.object(
                    view_class,
                    "_get_api_key_for_provider",
                    return_value="embedding-key",
                ),
                patch(
                    "tfc.utils.ssrf_guard.socket.getaddrinfo",
                    side_effect=_getaddrinfo,
                ) as resolve,
                patch("tfc.utils.lazy_extras.load_extra") as load_extra,
            ):
                manager.get_embeddings.return_value = [0.1, 0.2]
                result = view_class()._process_row(
                    rows[0], source, config, self.organization.id
                )

                assert result == (
                    VECTOR_DB_UNAVAILABLE_MESSAGE,
                    {"reason": VECTOR_DB_UNAVAILABLE_MESSAGE},
                )
                manager.get_embeddings.assert_not_called()
                resolve.assert_not_called()
                load_extra.assert_not_called()

    def test_public_address_constructs_the_client(self):
        dataset, _, _ = self.create_test_dataset(num_rows=1)
        secret = self._secret()
        target = "https://vectors.example.com:6333"

        for view_class in self.views:
            for sub_type in ("qdrant", "weaviate"):
                config = self._config(sub_type, target, secret.id)
                with (
                    self.subTest(view=view_class.__module__, sub_type=sub_type),
                    patch(
                        "tfc.utils.ssrf_guard._resolve_pinned_ip",
                        return_value="203.0.113.10",
                    ) as resolve,
                    patch("tfc.utils.lazy_extras.load_extra") as load_extra,
                ):
                    vendor = load_extra.return_value
                    vendor.QdrantClient.return_value.search.return_value = []
                    self._query(view_class(), sub_type, config, dataset)

                    resolved = [entry.args for entry in resolve.call_args_list]
                    if sub_type == "qdrant":
                        assert resolved == [("vectors.example.com",)]
                        vendor.QdrantClient.assert_called_once_with(
                            url=target, api_key="vector-value"
                        )
                    else:
                        # The client's derived gRPC host is checked as well.
                        assert resolved == [
                            ("vectors.example.com",),
                            ("grpc-vectors.example.com",),
                        ]
                        vendor.connect_to_wcs.assert_called_once()
                        call = vendor.connect_to_wcs.call_args
                        assert call.kwargs["cluster_url"] == target

    def test_non_ascii_host_is_looked_up_in_the_form_the_client_gets(self):
        """A non-ASCII host name is encoded once: the lookup and the client
        both use that ASCII name, so the client cannot reach a name other than
        the one that was checked."""
        dataset, _, _ = self.create_test_dataset(num_rows=1)
        secret = self._secret()
        target = "https://faß.example:6333"
        ascii_target = "https://xn--fa-hia.example:6333"

        for view_class in self.views:
            for sub_type in ("qdrant", "weaviate"):
                config = self._config(sub_type, target, secret.id)
                with (
                    self.subTest(view=view_class.__module__, sub_type=sub_type),
                    patch(
                        "tfc.utils.ssrf_guard._resolve_pinned_ip",
                        return_value="203.0.113.10",
                    ) as resolve,
                    patch("tfc.utils.lazy_extras.load_extra") as load_extra,
                ):
                    vendor = load_extra.return_value
                    vendor.QdrantClient.return_value.search.return_value = []
                    self._query(view_class(), sub_type, config, dataset)

                    resolved = [entry.args for entry in resolve.call_args_list]
                    assert resolved[0] == ("xn--fa-hia.example",)
                    if sub_type == "qdrant":
                        vendor.QdrantClient.assert_called_once_with(
                            url=ascii_target, api_key="vector-value"
                        )
                    else:
                        assert resolved[1:] == [("grpc-xn--fa-hia.example",)]
                        call = vendor.connect_to_wcs.call_args
                        assert call.kwargs["cluster_url"] == ascii_target

    def test_non_ascii_host_naming_an_internal_address_is_refused(self):
        """Some non-ASCII names encode to an IP literal (an ideographic full
        stop reads as a dot); the encoded name is what gets checked."""
        target = "http://" + "。".join(["127", "0", "0", "1"]) + ":6333"

        with patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve:
            for sub_type in ("qdrant", "weaviate"):
                with self.subTest(sub_type=sub_type):
                    error = self._address_error(sub_type, target)
                    assert error == ADDRESS_REFUSED_MESSAGE

        resolve.assert_not_called()

    @patch("model_hub.views.dynamic_columns.add_vector_db_column_async.delay")
    def test_url_with_parser_split_characters_is_refused_at_save(self, mock_task):
        dataset, columns, _ = self.create_test_dataset()
        secret = self._secret()
        url = reverse("add_vector_db_column", kwargs={"dataset_id": str(dataset.id)})

        with (
            patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve,
            patch("model_hub.views.dynamic_columns.model_manager") as manager,
            patch("tfc.utils.lazy_extras.load_extra") as load_extra,
        ):
            for sub_type in ("qdrant", "weaviate"):
                for index, target in enumerate(self.split_urls):
                    with self.subTest(sub_type=sub_type, target=target):
                        error = self._address_error(sub_type, target)
                        assert error == INVALID_URL_MESSAGE
                        response = self.client.post(
                            url,
                            data={
                                "column_id": str(columns[0].id),
                                "new_column_name": f"{sub_type} {index}",
                                **self._config(sub_type, target, secret.id),
                            },
                            format="json",
                        )
                        assert response.status_code == status.HTTP_400_BAD_REQUEST
                        body = json.dumps(response.json())
                        assert VECTOR_DB_UNAVAILABLE_MESSAGE in body

        resolve.assert_not_called()
        manager.get_embeddings.assert_not_called()
        load_extra.assert_not_called()
        mock_task.assert_not_called()
        assert not Column.objects.filter(
            dataset=dataset, source=SourceChoices.VECTOR_DB.value
        ).exists()

    def test_url_a_client_could_read_another_way_is_refused_without_a_lookup(self):
        """A backslash, whitespace or control character anywhere in a client
        URL, a host with other characters than a plain name or IPv6 literal,
        or a port that is not a number is refused by the address check and
        when the client is about to be built, so the client cannot read
        another host than the one that was checked."""
        cases = [
            ("qdrant", "https://public.example\\127.0.0.1/"),
            ("qdrant", "https://public\t.example:6333"),
            ("qdrant", "https://public\x01.example:6333"),
            ("qdrant", "https://public.example\xa0/collections"),
            ("qdrant", "https://public.example%2f127.0.0.1:6333"),
            ("qdrant", "https://public.example:63x3"),
            ("qdrant", "http://public.example//127.0.0.1:6333/"),
            ("qdrant", "http://public.example/.//127.0.0.1/"),
            ("qdrant", "http://public.example/a/..//127.0.0.1:6333/"),
            ("qdrant", "HTTP://public.example:6333"),
            ("weaviate", "HTTPS://cluster.example"),
            ("weaviate", "https://public.example\\127.0.0.1/"),
            ("weaviate", "public.example\\127.0.0.1"),
            ("weaviate", "public\x7f.example"),
            ("weaviate", "https://public.example%2f127.0.0.1"),
        ]

        with patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve:
            for sub_type, target in cases:
                with self.subTest(sub_type=sub_type, target=target):
                    assert self._address_error(sub_type, target) == INVALID_URL_MESSAGE
                    with pytest.raises(ApiColumnError) as refused:
                        check_client_address(target)
                    assert str(refused.value) == INVALID_URL_MESSAGE

        resolve.assert_not_called()

    def test_client_url_with_a_single_slash_path_prefix_is_accepted(self):
        assert url_address_error("https://public.example:6333/qdrant") is None
        assert url_address_error("http://public.example/a/b/") is None

    def test_url_with_parser_split_characters_is_refused_before_the_client(self):
        dataset, _, _ = self.create_test_dataset(num_rows=1)
        secret = self._secret()

        for view_class in self.views:
            for sub_type in ("qdrant", "weaviate"):
                for target in self.split_urls:
                    config = self._config(sub_type, target, secret.id)
                    with (
                        self.subTest(
                            view=view_class.__module__,
                            sub_type=sub_type,
                            target=target,
                        ),
                        patch("tfc.utils.ssrf_guard.socket.getaddrinfo") as resolve,
                        patch("tfc.utils.lazy_extras.load_extra") as load_extra,
                    ):
                        with pytest.raises(ApiColumnError) as refused:
                            self._query(view_class(), sub_type, config, dataset)

                        assert str(refused.value) == INVALID_URL_MESSAGE
                        resolve.assert_not_called()
                        load_extra.return_value.QdrantClient.assert_not_called()
                        load_extra.return_value.connect_to_wcs.assert_not_called()


def test_api_call_url_path_may_hold_a_space_or_backslash():
    """An API-call request quotes its URL and checks the host it connects to
    itself, so the vendor-client character rule does not apply to it."""
    assert api_url_error("https://api.example.com/search?q=a b") is None
    assert api_url_error("https://api.example.com/files\\report") is None
    assert api_url_error("https://api.example.com/a b/{{x}}") is None


@patch("model_hub.utils.api_column_request.safe_fetch")
def test_url_is_sent_without_surrounding_whitespace(fetch):
    send_api_request(method="GET", url="  https://api.example.com/data\n")

    assert fetch.call_args.args == ("https://api.example.com/data",)


@patch("model_hub.utils.api_column_request.safe_fetch")
def test_non_ascii_host_is_sent_in_ascii_form(fetch):
    send_api_request(method="GET", url="https://bücher.example:8443/api?q=1")

    assert fetch.call_args.args == ("https://xn--bcher-kva.example:8443/api?q=1",)


@patch("model_hub.utils.api_column_request.safe_fetch")
def test_non_ascii_host_without_an_ascii_form_is_refused(fetch):
    with pytest.raises(ApiColumnError) as refused:
        send_api_request(method="GET", url="https://bücher..example/api")

    assert str(refused.value) == INVALID_URL_MESSAGE
    fetch.assert_not_called()


@patch("model_hub.utils.api_column_request.safe_fetch")
def test_header_values_are_sent_without_surrounding_whitespace(fetch):
    send_api_request(
        method="GET",
        url="https://api.example.com/x",
        headers={"Authorization": "Bearer abc\n"},
    )
    assert fetch.call_args.kwargs["headers"]["Authorization"] == "Bearer abc"


@pytest.mark.parametrize(
    "headers",
    [{"X-Key": "abc\r\nInjected: 1"}, {"X\nKey": "abc"}, {"X-Key": "a\x00b"}],
)
@patch("model_hub.utils.api_column_request.safe_fetch")
def test_a_line_break_inside_a_header_is_refused(fetch, headers):
    with pytest.raises(ApiColumnError) as refused:
        send_api_request(method="GET", url="https://api.example.com/x", headers=headers)

    assert str(refused.value) == INVALID_HEADER_MESSAGE
    fetch.assert_not_called()
    assert api_column_error_cell(refused.value) == ApiColumnCellError(
        "request_invalid", INVALID_HEADER_MESSAGE
    )


@pytest.mark.django_db
class TestCodeColumnGuardsAndThrottles(DynamicColumnsBaseTestCase):
    """Fail-closed enforcement of CUSTOM_CODE_COLUMNS_ENABLED, CUSTOM_CODE_EVALS_PAUSED,
    and CodeColumnThrottle across all custom-code column paths."""

    CODE = "def main(**kwargs):\n    return 'RAN'\n"
    CONDITIONAL_CODE_CONFIG = [
        {
            "branch_type": "else",
            "condition": "",
            "branch_node_config": {
                "type": "extract_code",
                "config": {"code": "def main(**kwargs):\n    return 'RAN'\n"},
            },
        }
    ]

    def _create_code_column(self, dataset):
        return Column.objects.create(
            name="Code Col",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.PYTHON_CODE.value,
            dataset=dataset,
            status=StatusType.COMPLETED.value,
            metadata={"code": self.CODE, "concurrency": 2},
        )

    def test_all_four_paths_fail_closed_with_zero_executor_calls(self):
        for enabled, paused in ((False, True), (False, False), (True, True)):
            with self.subTest(enabled=enabled, paused=paused):
                self._assert_all_four_paths_fail_closed(enabled, paused)

    def _assert_all_four_paths_fail_closed(self, enabled, paused):
        from agentic_eval.core_evals.fi_utils import sandbox
        from model_hub.services import column_code

        dataset, _, rows = self.create_test_dataset(num_rows=3)
        code_col = self._create_code_column(dataset)
        cond_col = Column.objects.create(
            name="Cond Code Col",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.CONDITIONAL.value,
            dataset=dataset,
            status=StatusType.COMPLETED.value,
            metadata={"config": self.CONDITIONAL_CODE_CONFIG, "concurrency": 2},
        )

        with (
            override_settings(
                CUSTOM_CODE_COLUMNS_ENABLED=enabled,
                CUSTOM_CODE_EVALS_PAUSED=paused,
            ),
            patch.object(
                sandbox,
                "_call_executor_service",
                return_value={"status": "success", "data": "RAN"},
            ) as executor_call,
            patch(
                "model_hub.views.dynamic_columns.execute_python_code_async.delay"
            ) as mock_code_delay,
            patch(
                "model_hub.views.dynamic_columns.conditional_column_async.delay"
            ) as mock_cond_delay,
        ):
            # 1) POST preview/execute_code/
            preview_url = reverse(
                "preview-dataset-operation",
                kwargs={
                    "dataset_id": str(dataset.id),
                    "operation_type": "execute_code",
                },
            )
            resp = self.client.post(
                preview_url, data={"code": self.CODE}, format="json"
            )
            assert resp.status_code == status.HTTP_400_BAD_REQUEST
            assert executor_call.call_count == 0

            # 1b) POST preview/conditional/ with extract_code branch
            preview_cond_url = reverse(
                "preview-dataset-operation",
                kwargs={
                    "dataset_id": str(dataset.id),
                    "operation_type": "conditional",
                },
            )
            resp = self.client.post(
                preview_cond_url,
                data={"config": self.CONDITIONAL_CODE_CONFIG},
                format="json",
            )
            assert resp.status_code == status.HTTP_400_BAD_REQUEST
            assert executor_call.call_count == 0

            # 2) POST rerun-operation/ for execute_code & conditional extract_code
            rerun_url = reverse(
                "rerun-operation", kwargs={"column_id": str(code_col.id)}
            )
            resp = self.client.post(
                rerun_url, data={"operation_type": "execute_code"}, format="json"
            )
            assert resp.status_code == status.HTTP_400_BAD_REQUEST
            mock_code_delay.assert_not_called()
            code_col.refresh_from_db()
            assert code_col.status == StatusType.COMPLETED.value

            rerun_cond_url = reverse(
                "rerun-operation", kwargs={"column_id": str(cond_col.id)}
            )
            resp = self.client.post(
                rerun_cond_url, data={"operation_type": "conditional"}, format="json"
            )
            assert resp.status_code == status.HTTP_400_BAD_REQUEST
            mock_cond_delay.assert_not_called()

            # 3) ConditionalColumnView POST and _process_branch extract_code
            cond_url = reverse(
                "conditional-column", kwargs={"dataset_id": str(dataset.id)}
            )
            resp = self.client.post(
                cond_url,
                data={
                    "config": self.CONDITIONAL_CODE_CONFIG,
                    "new_column_name": "Blocked Cond Code",
                },
                format="json",
            )
            assert resp.status_code == status.HTTP_400_BAD_REQUEST
            mock_cond_delay.assert_not_called()

            val, infos = ConditionalColumnView()._process_branch(
                rows[0], self.CONDITIONAL_CODE_CONFIG[0]
            )
            assert val is None
            assert infos and "reason" in infos
            assert executor_call.call_count == 0

            # 4) Control: direct legacy _execute_python_code and column_code.run_row
            val, infos = ExecutePythonCodeView()._execute_python_code(
                rows[0], self.CODE
            )
            assert val is None
            assert infos and "reason" in infos
            val, infos = (
                develop_dataset_views.ExecutePythonCodeView()._execute_python_code(
                    rows[0], self.CODE
                )
            )
            assert val is None
            assert infos and "reason" in infos
            with pytest.raises(column_code.ColumnCodeSetupError):
                column_code.run_row(rows[0], self.CODE, target_column_id=code_col.id)
            assert executor_call.call_count == 0

    def test_code_column_throttle_enforced_across_views_when_enabled(self):
        from django.core.cache import cache

        from model_hub.throttles import CodeColumnThrottle
        from model_hub.views.dynamic_columns import (
            PreviewDatasetOperationView,
            RerunOperationView,
        )

        assert PreviewDatasetOperationView.platform_throttle is CodeColumnThrottle
        assert RerunOperationView.platform_throttle is CodeColumnThrottle
        assert ConditionalColumnView.platform_throttle is CodeColumnThrottle
        assert ExecutePythonCodeView.platform_throttle is CodeColumnThrottle

        dataset, _, _ = self.create_test_dataset(num_rows=1)
        code_col = self._create_code_column(dataset)
        cache.clear()

        with (
            override_settings(
                CUSTOM_CODE_COLUMNS_ENABLED=True,
                CUSTOM_CODE_EVALS_PAUSED=False,
                CODE_COLUMN_USER_THROTTLE_RATE="1/min",
                CODE_COLUMN_ORG_THROTTLE_RATE="10/min",
            ),
            patch(
                "agentic_eval.core_evals.fi_utils.sandbox.execute_sandboxed_python",
                return_value={"status": "success", "data": "OK"},
            ),
            patch("model_hub.views.dynamic_columns.execute_python_code_async.delay"),
            patch("model_hub.views.dynamic_columns.conditional_column_async.delay"),
        ):
            preview_url = reverse(
                "preview-dataset-operation",
                kwargs={
                    "dataset_id": str(dataset.id),
                    "operation_type": "execute_code",
                },
            )
            first = self.client.post(
                preview_url, data={"code": self.CODE}, format="json"
            )
            assert first.status_code == status.HTTP_200_OK

            # Second code request within 1/min budget is throttled across views.
            second = self.client.post(
                preview_url, data={"code": self.CODE}, format="json"
            )
            assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS

            rerun_url = reverse(
                "rerun-operation", kwargs={"column_id": str(code_col.id)}
            )
            rerun_resp = self.client.post(
                rerun_url, data={"operation_type": "execute_code"}, format="json"
            )
            assert rerun_resp.status_code == status.HTTP_429_TOO_MANY_REQUESTS

            cond_url = reverse(
                "conditional-column", kwargs={"dataset_id": str(dataset.id)}
            )
            cond_resp = self.client.post(
                cond_url,
                data={
                    "config": self.CONDITIONAL_CODE_CONFIG,
                    "new_column_name": "Throttled Cond",
                },
                format="json",
            )
            assert cond_resp.status_code == status.HTTP_429_TOO_MANY_REQUESTS

            # Non-code preview still passes (not counted against CodeColumnThrottle).
            non_code_cond_resp = self.client.post(
                cond_url,
                data={
                    "config": [
                        {
                            "branch_type": "else",
                            "condition": "",
                            "branch_node_config": {
                                "type": "static_value",
                                "config": {"value": "plain"},
                            },
                        }
                    ],
                    "new_column_name": "Plain Cond",
                },
                format="json",
            )
            assert non_code_cond_resp.status_code == status.HTTP_200_OK


@pytest.mark.parametrize(
    "enabled,paused",
    [
        (False, True),
        (False, False),
        (True, True),
    ],
)
def test_code_column_workers_fail_closed_before_db_or_executor(enabled, paused):
    """Worker activities refuse before touching the DB or calling the executor."""
    from temporalio.exceptions import ApplicationError

    from agentic_eval.core_evals.fi_utils import sandbox
    from model_hub.services import column_code
    from model_hub.views.dynamic_columns import execute_python_code_async

    code = TestCodeColumnGuardsAndThrottles.CODE
    cond_cfg = TestCodeColumnGuardsAndThrottles.CONDITIONAL_CODE_CONFIG
    expected_exc = ApplicationError if not enabled else column_code.ColumnCodeSetupError
    fake_id = str(uuid.uuid4())

    with (
        override_settings(
            CUSTOM_CODE_COLUMNS_ENABLED=enabled,
            CUSTOM_CODE_EVALS_PAUSED=paused,
        ),
        patch.object(
            sandbox,
            "_call_executor_service",
            return_value={"status": "success", "data": "RAN"},
        ) as executor_call,
        # The temporal_activity wrapper closes stale connections; without a DB
        # fixture that reaches the database whenever an earlier test on the
        # same worker left a connection open.
        patch("tfc.temporal.drop_in.decorator.close_old_connections"),
    ):
        with pytest.raises(expected_exc):
            execute_python_code_async(code, fake_id, 2, fake_id, is_rerun=True)
        with pytest.raises(expected_exc):
            execute_python_code_async(code, fake_id, 2, fake_id, is_rerun=False)
        with pytest.raises(expected_exc):
            develop_dataset_views.execute_python_code_async(code, fake_id, 2, fake_id)
        with pytest.raises(expected_exc):
            conditional_column_async(cond_cfg, fake_id, 2, fake_id, is_rerun=True)
        with pytest.raises(expected_exc):
            develop_dataset_views.conditional_column_async(
                cond_cfg, fake_id, 2, fake_id
            )
        assert executor_call.call_count == 0
