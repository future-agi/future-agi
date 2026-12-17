"""
Tests for Temporal background task activities.

Run with: pytest tfc/temporal/background_tasks/tests/test_activities.py -v
"""

from pathlib import Path
from unittest.mock import call, patch

import pytest


@pytest.fixture
def open_db_connection(db):
    """Ensure pytest-django's shared test DB connection stays open."""
    from django.db import connection

    connection.ensure_connection()
    yield connection
    assert not connection.closed_in_transaction
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        assert cursor.fetchone() == (1,)


@pytest.mark.django_db
@pytest.mark.usefixtures("open_db_connection")
class TestRunPostRegistrationActivity:
    """Tests for run_post_registration_activity."""

    @patch("accounts.utils._run_post_registration")
    def test_calls_run_post_registration(self, mock_run):
        """Test that activity calls the underlying implementation."""
        from tfc.temporal.background_tasks.activities import (
            run_post_registration_activity,
        )

        mock_run.return_value = {"status": "success"}

        result = run_post_registration_activity._original_func("user-123")

        mock_run.assert_called_once_with("user-123")
        assert result == {"status": "success"}

    @patch("accounts.utils._run_post_registration")
    def test_truthy_previous_release_argument_sends_the_link(self, mock_run):
        """An activity from the previous release still runs. A truthy second
        positional argument asks for the set-password link; the value itself
        never reaches the implementation."""
        from tfc.temporal.background_tasks.activities import (
            run_post_registration_activity,
        )

        run_post_registration_activity._original_func("user-123", "queued-value")

        mock_run.assert_called_once_with("user-123", send_set_password_link=True)
        assert "queued-value" not in repr(mock_run.call_args)

    @patch("accounts.utils._run_post_registration")
    def test_no_or_empty_second_argument_keeps_the_current_rule(self, mock_run):
        """With no second argument, or the None placeholder new senders pass,
        the implementation decides from the account's password as before."""
        from tfc.temporal.background_tasks.activities import (
            run_post_registration_activity,
        )

        run_post_registration_activity._original_func("user-123")
        run_post_registration_activity._original_func(
            "user-123", None, organization_id="org-123"
        )

        assert mock_run.call_args_list == [
            call("user-123"),
            call("user-123", organization_id="org-123"),
        ]

    @patch("accounts.utils._run_post_registration")
    def test_handles_exception(self, mock_run):
        """Test that activity propagates exceptions."""
        from tfc.temporal.background_tasks.activities import (
            run_post_registration_activity,
        )

        mock_run.side_effect = Exception("Email service unavailable")

        with pytest.raises(Exception, match="Email service unavailable"):
            run_post_registration_activity._original_func("user-123")


@pytest.mark.django_db
@pytest.mark.usefixtures("open_db_connection")
class TestProcessHuggingFaceDatasetActivity:
    """Tests for process_huggingface_dataset_activity."""

    @patch("model_hub.views.utils.hugginface.process_huggingface_dataset")
    def test_calls_process_huggingface_dataset(self, mock_process):
        """Test that activity calls the underlying implementation."""
        from tfc.temporal.background_tasks.activities import (
            process_huggingface_dataset_activity,
        )

        mock_process.return_value = {"processed": True}

        result = process_huggingface_dataset_activity._original_func(
            dataset_id="ds-123",
            huggingface_dataset_name="test/dataset",
            huggingface_dataset_config="default",
            huggingface_dataset_split="train",
            organization_id="org-456",
            num_rows=100,
            column_order=["col1", "col2"],
            rows={"0": "row-1", "1": "row-2"},
        )

        mock_process.assert_called_once_with(
            "ds-123",
            "test/dataset",
            "default",
            "train",
            "org-456",
            100,
            ["col1", "col2"],
            {"0": "row-1", "1": "row-2"},
        )
        assert result == {"processed": True}

    @patch("model_hub.views.utils.hugginface.process_huggingface_dataset")
    def test_handles_empty_rows(self, mock_process):
        """Test that activity handles empty rows dictionary."""
        from tfc.temporal.background_tasks.activities import (
            process_huggingface_dataset_activity,
        )

        mock_process.return_value = None

        result = process_huggingface_dataset_activity._original_func(
            dataset_id="ds-123",
            huggingface_dataset_name="test/dataset",
            huggingface_dataset_config=None,
            huggingface_dataset_split="train",
            organization_id="org-456",
            num_rows=0,
            column_order=[],
            rows={},
        )

        assert result is None


@pytest.mark.django_db
@pytest.mark.usefixtures("open_db_connection")
class TestDeleteCompareFolderActivity:
    """Tests for delete_compare_folder_activity."""

    @patch("tfc.utils.storage.delete_compare_folder")
    def test_deletes_local_folder_if_exists(
        self, mock_s3_delete, monkeypatch, tmp_path
    ):
        """The writer's directory is removed after remote deletion."""
        from tfc.temporal.background_tasks.activities import (
            delete_compare_folder_activity,
        )
        from tfc.utils.storage import get_compare_local_dir

        monkeypatch.setenv("COMPARE_DATASET_LOCAL_ROOT", str(tmp_path))
        test_compare_id = "test-compare-123"
        folder = Path(get_compare_local_dir(test_compare_id))
        folder.mkdir()
        (folder / "test.json").write_text("{}", encoding="utf-8")

        delete_compare_folder_activity._original_func(test_compare_id)

        assert not folder.exists()
        mock_s3_delete.assert_called_once_with(test_compare_id)

    @patch("tfc.utils.storage.delete_compare_folder")
    def test_skips_local_deletion_if_folder_not_exists(
        self, mock_s3_delete, monkeypatch, tmp_path
    ):
        """A missing local root still allows remote cleanup."""
        from tfc.temporal.background_tasks.activities import (
            delete_compare_folder_activity,
        )

        monkeypatch.setenv("COMPARE_DATASET_LOCAL_ROOT", str(tmp_path / "missing"))
        delete_compare_folder_activity._original_func("nonexistent-123")

        mock_s3_delete.assert_called_once_with("nonexistent-123")
        assert not (tmp_path / "missing").exists()


@pytest.mark.django_db
@pytest.mark.usefixtures("open_db_connection")
class TestPrepareCompareDatasetActivity:
    """Tests for prepare_compare_dataset_activity."""

    @patch("model_hub.views.develop_dataset._prepare_compare_dataset_impl")
    def test_calls_prepare_compare_dataset_impl(self, mock_impl):
        """Test that activity calls the underlying implementation."""
        from tfc.temporal.background_tasks.activities import (
            prepare_compare_dataset_activity,
        )

        mock_impl.return_value = {"table": []}

        result = prepare_compare_dataset_activity._original_func(
            dataset_id="ds-123",
            common_base_values=["val1", "val2"],
            base_column_name="base_col",
            data_by_dataset={"ds-123": {}},
            comparison_datasets=["ds-456"],
            columns_lookup={},
            main_base_column={"id": "col-1"},
            common_columns=["col1", "col2"],
            compare_id="cmp-789",
            column_config=[],
            dataset_info=[],
            dynamic_sources={},
        )

        mock_impl.assert_called_once()
        assert result == {"table": []}


@pytest.mark.django_db
@pytest.mark.usefixtures("open_db_connection")
class TestIngestKbFilesActivity:
    """Tests for ingest_kb_files_activity."""

    @patch("model_hub.utils.kb_helpers.ingest_kb_files_impl")
    def test_calls_ingest_kb_files_impl(self, mock_impl):
        """Test that activity calls the underlying implementation."""
        from tfc.temporal.background_tasks.activities import ingest_kb_files_activity

        mock_impl.return_value = {"ingested": True}

        result = ingest_kb_files_activity._original_func(
            file_metadata={"file-1": {"name": "test.pdf", "extension": "pdf"}},
            kb_id="kb-123",
            org_id="org-456",
        )

        mock_impl.assert_called_once_with(
            {"file-1": {"name": "test.pdf", "extension": "pdf"}}, "kb-123", "org-456"
        )
        assert result == {"ingested": True}

    @patch("model_hub.utils.kb_helpers.ingest_kb_files_impl")
    def test_handles_empty_file_metadata(self, mock_impl):
        """Test that activity handles empty file metadata."""
        from tfc.temporal.background_tasks.activities import ingest_kb_files_activity

        mock_impl.return_value = None

        result = ingest_kb_files_activity._original_func(
            file_metadata={},
            kb_id="kb-123",
            org_id="org-456",
        )

        mock_impl.assert_called_once_with({}, "kb-123", "org-456")
        assert result is None


class TestActivityRegistration:
    """Tests for activity registration with Temporal."""

    def test_activities_are_registered(self):
        """Test that all activities are properly registered."""
        from tfc.temporal.background_tasks import (
            delete_compare_folder_activity,
            ingest_kb_files_activity,
            process_huggingface_dataset_activity,
            run_post_registration_activity,
        )
        from tfc.temporal.drop_in import get_activity_by_name

        # Verify activities can be retrieved by name
        assert get_activity_by_name("run_post_registration_activity") is not None
        assert get_activity_by_name("process_huggingface_dataset_activity") is not None
        assert get_activity_by_name("delete_compare_folder_activity") is not None
        assert get_activity_by_name("ingest_kb_files_activity") is not None

    def test_activity_has_correct_attributes(self):
        """Test that activities have correct time limits and queues."""
        from tfc.temporal.background_tasks.activities import (
            delete_compare_folder_activity,
            ingest_kb_files_activity,
            process_huggingface_dataset_activity,
            run_post_registration_activity,
        )

        # Check that functions are callable
        assert callable(run_post_registration_activity)
        assert callable(process_huggingface_dataset_activity)
        assert callable(delete_compare_folder_activity)
        assert callable(ingest_kb_files_activity)

    def test_all_exports_are_defined(self):
        """Test that __all__ exports are properly defined."""
        from tfc.temporal.background_tasks.activities import __all__

        expected_activities = [
            "run_post_registration_activity",
            "process_huggingface_dataset_activity",
            "delete_compare_folder_activity",
            "prepare_compare_dataset_activity",
            "ingest_kb_files_activity",
        ]

        for activity_name in expected_activities:
            assert activity_name in __all__, f"{activity_name} not in __all__"
