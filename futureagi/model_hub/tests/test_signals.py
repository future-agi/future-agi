"""Tests for model_hub signals."""

from unittest.mock import patch

import pytest
from django.db import transaction

pytestmark = pytest.mark.django_db

SYNC_PATH = "agent_playground.services.prompt_sync.sync_nodes_for_prompt_version"


class TestPromptVersionSignals:
    """Test Django signals for PromptVersion model."""

    @patch(SYNC_PATH)
    def test_signal_triggered_on_variable_change(
        self, mock_sync, prompt_version, django_capture_on_commit_callbacks
    ):
        """Test that signal fires when variables change."""
        # Initial save
        prompt_version.prompt_config_snapshot = {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "Hi {{name}}"}],
                }
            ],
            "configuration": {},
        }
        prompt_version.variable_names = {"name": []}
        with django_capture_on_commit_callbacks(execute=True):
            prompt_version.save()

        # Clear mock calls from initial save
        mock_sync.reset_mock()

        # Update with new variable
        prompt_version.variable_names = {"name": [], "city": []}
        with django_capture_on_commit_callbacks(execute=True):
            prompt_version.save()

        # Verify sync was called once, with the committed row
        mock_sync.assert_called_once()
        synced = mock_sync.call_args[0][0]
        assert synced == prompt_version
        assert synced is not prompt_version
        assert synced.variable_names == {"name": [], "city": []}

    @patch(SYNC_PATH)
    def test_signal_not_triggered_on_metadata_change(
        self, mock_sync, prompt_version, django_capture_on_commit_callbacks
    ):
        """Test that signal doesn't fire for irrelevant changes."""
        # Set initial state
        prompt_version.prompt_config_snapshot = {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "Hi {{name}}"}],
                }
            ],
            "configuration": {},
        }
        prompt_version.variable_names = {"name": []}
        with django_capture_on_commit_callbacks(execute=True):
            prompt_version.save()

        # Clear mock calls from initial save
        mock_sync.reset_mock()

        # Update irrelevant field (metadata)
        prompt_version.metadata = {"key": "value"}
        with django_capture_on_commit_callbacks(execute=True):
            prompt_version.save()

        # Verify sync was NOT called
        assert not mock_sync.called

    @patch(SYNC_PATH)
    def test_signal_triggered_on_response_format_change(
        self, mock_sync, prompt_version, django_capture_on_commit_callbacks
    ):
        """Test that signal fires when response_format changes."""
        # Initial save
        prompt_version.prompt_config_snapshot = {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "Hi"}],
                }
            ],
            "configuration": {"response_format": {"type": "text"}},
        }
        prompt_version.variable_names = {}
        with django_capture_on_commit_callbacks(execute=True):
            prompt_version.save()

        # Clear mock calls from initial save
        mock_sync.reset_mock()

        # Update response_format
        prompt_version.prompt_config_snapshot = {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "Hi"}],
                }
            ],
            "configuration": {"response_format": {"type": "json_object"}},
        }
        with django_capture_on_commit_callbacks(execute=True):
            prompt_version.save()

        # Verify sync was called
        mock_sync.assert_called_once()
        assert mock_sync.call_args[0][0] == prompt_version

    @patch(SYNC_PATH)
    def test_signal_not_triggered_on_creation(
        self, mock_sync, organization, workspace, django_capture_on_commit_callbacks
    ):
        """Test that signal doesn't fire when PromptVersion is first created."""
        from model_hub.models.run_prompt import PromptTemplate, PromptVersion

        # Create new PromptTemplate
        template = PromptTemplate.objects.create(
            name="Test Template",
            organization=organization,
            workspace=workspace,
        )

        # Create new PromptVersion (created=True)
        with django_capture_on_commit_callbacks(execute=True):
            PromptVersion.objects.create(
                original_template=template,
                prompt_config_snapshot={
                    "messages": [
                        {
                            "role": "user",
                            "content": [{"type": "text", "text": "Hi {{name}}"}],
                        }
                    ],
                    "configuration": {"response_format": {"type": "text"}},
                },
                variable_names={"name": []},
            )

        # Verify sync was NOT called (because created=True)
        assert not mock_sync.called

    @patch(SYNC_PATH)
    def test_sync_waits_for_commit(
        self, mock_sync, prompt_version, django_capture_on_commit_callbacks
    ):
        """Graph sync must not run while the saving transaction is open."""
        prompt_version.variable_names = {"name": []}
        prompt_version.save()
        mock_sync.reset_mock()

        with django_capture_on_commit_callbacks() as callbacks:
            with transaction.atomic():
                prompt_version.variable_names = {"name": [], "city": []}
                prompt_version.save()
                assert not mock_sync.called

        assert not mock_sync.called
        for callback in callbacks:
            callback()
        mock_sync.assert_called_once()

    @patch(SYNC_PATH)
    def test_sync_skipped_on_rollback(
        self, mock_sync, prompt_version, django_capture_on_commit_callbacks
    ):
        """A rolled-back version write leaves the graph untouched."""
        prompt_version.variable_names = {"name": []}
        prompt_version.save()
        mock_sync.reset_mock()

        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            with transaction.atomic():
                prompt_version.variable_names = {"name": [], "city": []}
                prompt_version.save()
                transaction.set_rollback(True)

        assert callbacks == []
        assert not mock_sync.called

    @patch(SYNC_PATH, side_effect=RuntimeError("sync boom"))
    def test_sync_failure_does_not_raise(
        self, mock_sync, prompt_version, django_capture_on_commit_callbacks
    ):
        """The version write has committed; a failed sync is only logged."""
        prompt_version.variable_names = {"name": []}
        prompt_version.save()

        prompt_version.variable_names = {"name": [], "city": []}
        with django_capture_on_commit_callbacks(execute=True):
            prompt_version.save()

        mock_sync.assert_called_once()
