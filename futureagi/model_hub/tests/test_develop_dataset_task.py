"""Tests for synthetic dataset creation task exception handling.

Verifies that the create_synthetic_dataset task correctly persists failure
information to the Dataset model and cleans up stale task-manager cache
entries.  See issue #1585.
"""

from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Dataset
from model_hub.tasks.develop_dataset import (
    SYNTHETIC_GENERIC_FAILURE_MESSAGE,
    SYNTHETIC_USAGE_LIMIT_MESSAGE,
    SyntheticDataUsageLimitExceeded,
)


@pytest.mark.django_db
class TestCreateSyntheticDatasetFailureHandling(TestCase):
    """Exception handler in create_synthetic_dataset must persist the
    failure so the frontend can read it via the dataset-detail API."""

    def setUp(self):
        """Create a minimal Dataset row that the except block can update."""
        # Dataset has required FK fields (organization, user via BaseModel
        # auto-assignment).  We cannot create one inline without a full
        # setup, so we mock Dataset.objects.get and verify via the mock.
        self.dataset_id = "00000000-0000-0000-0000-000000000001"

    @patch("model_hub.tasks.develop_dataset.Dataset.no_workspace_objects")
    @patch("model_hub.tasks.develop_dataset.SyntheticTaskManager")
    def test_exception_handler_sets_status_and_failure_reason(
        self, mock_task_manager_cls, mock_dataset_objects
    ):
        """When the task body raises, the except block writes FAILED +
        failure_reason and clears the task-manager cache."""
        from model_hub.tasks.develop_dataset import create_synthetic_dataset

        # Arrange
        mock_dataset = MagicMock(spec=Dataset)
        # The handler locks the row: select_for_update().filter().first().
        mock_dataset_objects.select_for_update.return_value.filter.return_value.first.return_value = mock_dataset
        mock_task_manager = MagicMock()
        mock_task_manager_cls.return_value = mock_task_manager

        # Make the task body blow up immediately (Organization lookup).
        side_effect = ValueError("Usage limit exceeded for this organization")

        # Act – the except block should catch ValueError and persist reason.
        with patch(
            "model_hub.tasks.develop_dataset.Organization.objects.get",
            side_effect=side_effect,
        ):
            with pytest.raises(ValueError):
                create_synthetic_dataset(
                    validated_data={},
                    dataset_id=self.dataset_id,
                    organization_id="org-1",
                    creating_synthetic_dataset=True,
                )

        # Assert – model updates.
        assert mock_dataset.status == StatusType.FAILED.value  # noqa: PT017
        # Raw exception text is never shown to users; only a fixed message.
        assert (  # noqa: PT017
            mock_dataset.failure_reason == SYNTHETIC_GENERIC_FAILURE_MESSAGE
        )
        mock_dataset.save.assert_called()
        # Organization lookup failed before task_manager was initialised, so
        # clear_task_data was never called — the except block guards against
        # task_manager being None.
        mock_task_manager.clear_task_data.assert_not_called()

    @patch("model_hub.tasks.develop_dataset.Dataset.no_workspace_objects")
    @patch("model_hub.tasks.develop_dataset.SyntheticTaskManager")
    def test_exception_handler_hides_internal_error_details(
        self, mock_task_manager_cls, mock_dataset_objects
    ):
        """Internal details in exception text (hosts, SQL, keys) must not
        reach failure_reason, which the dataset-detail API returns."""
        from model_hub.tasks.develop_dataset import create_synthetic_dataset

        mock_dataset = MagicMock(spec=Dataset)
        # The handler locks the row: select_for_update().filter().first().
        mock_dataset_objects.select_for_update.return_value.filter.return_value.first.return_value = mock_dataset
        mock_task_manager_cls.return_value = MagicMock()

        side_effect = RuntimeError(
            "connection to db-internal.svc:5432 failed; api_key=sk-secret"
        )

        with patch(
            "model_hub.tasks.develop_dataset.Organization.objects.get",
            side_effect=side_effect,
        ):
            with pytest.raises(RuntimeError):
                create_synthetic_dataset(
                    validated_data={},
                    dataset_id=self.dataset_id,
                    organization_id="org-1",
                    creating_synthetic_dataset=True,
                )

        assert (  # noqa: PT017
            mock_dataset.failure_reason == SYNTHETIC_GENERIC_FAILURE_MESSAGE
        )
        assert "sk-secret" not in mock_dataset.failure_reason  # noqa: PT017
        assert "db-internal" not in mock_dataset.failure_reason  # noqa: PT017

    @patch("model_hub.tasks.develop_dataset.Dataset.no_workspace_objects")
    @patch("model_hub.tasks.develop_dataset.SyntheticTaskManager")
    def test_exception_handler_maps_usage_limit_to_fixed_message(
        self, mock_task_manager_cls, mock_dataset_objects
    ):
        """A usage-limit refusal is user-actionable, so it gets its own
        fixed message, and still propagates as a ValueError."""
        from types import SimpleNamespace

        from model_hub.tasks.develop_dataset import create_synthetic_dataset
        from tfc.utils.evaluation_denials import is_final_usage_refusal

        mock_dataset = MagicMock(spec=Dataset)
        # The handler locks the row: select_for_update().filter().first().
        mock_dataset_objects.select_for_update.return_value.filter.return_value.first.return_value = mock_dataset
        mock_task_manager_cls.return_value = MagicMock()

        paused = SimpleNamespace(
            allowed=False,
            error_code="BUDGET_PAUSED",
            reason="plan quota 0/100 left",
        )

        with (
            patch(
                "model_hub.tasks.develop_dataset.Organization.objects.get",
                return_value=SimpleNamespace(id="org-1"),
            ),
            patch(
                "model_hub.tasks.develop_dataset._is_superseded_synthetic_request",
                return_value=False,
            ),
            patch("ee.usage.services.metering.check_usage", return_value=paused),
        ):
            with pytest.raises(SyntheticDataUsageLimitExceeded) as exc_info:
                create_synthetic_dataset(
                    validated_data={},
                    dataset_id=self.dataset_id,
                    organization_id="org-1",
                    creating_synthetic_dataset=True,
                )

        assert is_final_usage_refusal(exc_info.value) is True
        assert exc_info.value.code == "BUDGET_PAUSED"
        assert mock_dataset.status == StatusType.FAILED.value  # noqa: PT017
        assert (  # noqa: PT017
            mock_dataset.failure_reason == SYNTHETIC_USAGE_LIMIT_MESSAGE
        )

    @patch("model_hub.tasks.develop_dataset.Dataset.no_workspace_objects")
    @patch("model_hub.tasks.develop_dataset.SyntheticTaskManager")
    def test_exception_handler_still_raises_after_persisting(
        self, mock_task_manager_cls, mock_dataset_objects
    ):
        """The original exception must propagate even when persistence
        succeeds – Celery needs to see the failure for retries/seeds."""
        from model_hub.tasks.develop_dataset import create_synthetic_dataset

        mock_dataset = MagicMock(spec=Dataset)
        # The handler locks the row: select_for_update().filter().first().
        mock_dataset_objects.select_for_update.return_value.filter.return_value.first.return_value = mock_dataset
        mock_task_manager_cls.return_value = MagicMock()

        original_error = RuntimeError("agent execution failed")

        with patch(
            "model_hub.tasks.develop_dataset.Organization.objects.get",
            side_effect=original_error,
        ):
            with pytest.raises(RuntimeError) as exc_info:
                create_synthetic_dataset(
                    validated_data={},
                    dataset_id=self.dataset_id,
                    organization_id="org-1",
                    creating_synthetic_dataset=True,
                )

        assert exc_info.value is original_error

    @patch("model_hub.tasks.develop_dataset.Dataset.no_workspace_objects")
    @patch("model_hub.tasks.develop_dataset.SyntheticTaskManager")
    def test_exception_handler_survives_dataset_lookup_failure(
        self, mock_task_manager_cls, mock_dataset_objects
    ):
        """If even Dataset.objects.get fails, the handler logs the inner
        error and re-raises the original – it must not double-fault."""
        from model_hub.tasks.develop_dataset import create_synthetic_dataset

        # The locked dataset lookup raises, so the except block's inner
        # try/except kicks in.
        mock_dataset_objects.select_for_update.return_value.filter.return_value.first.side_effect = Dataset.DoesNotExist(
            "Dataset matching query does not exist."
        )
        mock_task_manager_cls.return_value = MagicMock()

        original_error = ValueError("something broke")

        with patch(
            "model_hub.tasks.develop_dataset.Organization.objects.get",
            side_effect=original_error,
        ):
            with pytest.raises(ValueError) as exc_info:
                create_synthetic_dataset(
                    validated_data={},
                    dataset_id=self.dataset_id,
                    organization_id="org-1",
                    creating_synthetic_dataset=True,
                )

        # The *original* error propagates, not the DoesNotExist.
        assert exc_info.value is original_error
        # Organization lookup failed before task_manager was initialised;
        # the except block guards against task_manager being None.
        mock_task_manager_cls.return_value.clear_task_data.assert_not_called()
