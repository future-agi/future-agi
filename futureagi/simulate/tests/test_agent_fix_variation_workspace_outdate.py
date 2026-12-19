"""Unit tests for ownership-fenced variation workspace outdate and sweep retry."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.services import agent_fix_variations as variations


@pytest.mark.unit
def test_outdate_workspace_skips_rotation_and_retire_when_token_changed() -> None:
    conv_id = uuid.uuid4()
    env_id = uuid.uuid4()
    locked_env = SimpleNamespace(
        id=env_id,
        payload={
            "metadata": {
                "conversation_checkpoints": {
                    str(conv_id): {"draft_basis": {"token": "newer-user-token"}}
                }
            }
        },
        save=MagicMock(),
    )
    job_qs = MagicMock()
    job_qs.select_for_update.return_value.get.return_value = locked_env
    on_commit_callbacks: list = []

    @contextmanager
    def _fake_atomic():
        yield

    with (
        patch.object(variations.transaction, "atomic", _fake_atomic),
        patch.object(
            variations.transaction,
            "on_commit",
            side_effect=lambda fn: on_commit_callbacks.append(fn),
        ),
        patch(
            "simulate.services.agent_fix_variations.HostedHarnessJob",
            SimpleNamespace(no_workspace_objects=job_qs),
        ),
    ):
        rotated = variations._outdate_workspace(
            SimpleNamespace(id=env_id),
            SimpleNamespace(id=conv_id),
            expected_token="epoch-original-token",
            retire=True,
        )

    assert rotated is False
    assert (
        locked_env.payload["metadata"]["conversation_checkpoints"][str(conv_id)][
            "draft_basis"
        ]["token"]
        == "newer-user-token"
    )
    locked_env.save.assert_not_called()
    assert on_commit_callbacks == []


@pytest.mark.unit
def test_outdate_workspace_rotates_token_when_expected_token_matches() -> None:
    conv_id = uuid.uuid4()
    env_id = uuid.uuid4()
    locked_env = SimpleNamespace(
        id=env_id,
        payload={
            "metadata": {
                "conversation_checkpoints": {
                    str(conv_id): {"draft_basis": {"token": "epoch-original-token"}}
                }
            }
        },
        save=MagicMock(),
    )
    job_qs = MagicMock()
    job_qs.select_for_update.return_value.get.return_value = locked_env
    on_commit_callbacks: list = []

    @contextmanager
    def _fake_atomic():
        yield

    with (
        patch.object(variations.transaction, "atomic", _fake_atomic),
        patch.object(
            variations.transaction,
            "on_commit",
            side_effect=lambda fn: on_commit_callbacks.append(fn),
        ),
        patch(
            "simulate.services.agent_fix_variations.HostedHarnessJob",
            SimpleNamespace(no_workspace_objects=job_qs),
        ),
    ):
        rotated = variations._outdate_workspace(
            SimpleNamespace(id=env_id),
            SimpleNamespace(id=conv_id),
            expected_token="epoch-original-token",
            retire=True,
        )

    assert rotated is True
    new_token = locked_env.payload["metadata"]["conversation_checkpoints"][
        str(conv_id)
    ]["draft_basis"]["token"]
    assert new_token != "epoch-original-token"
    locked_env.save.assert_called_once_with(update_fields=["payload", "updated_at"])
    assert len(on_commit_callbacks) == 1


@pytest.mark.unit
def test_stop_writing_records_pending_outdate_on_failure_and_sweep_retries_it() -> None:
    conv_id = uuid.uuid4()
    env_id = uuid.uuid4()
    fix_run_id = uuid.uuid4()
    conv = SimpleNamespace(id=conv_id)
    env = SimpleNamespace(id=env_id, payload={})
    fix_run = SimpleNamespace(
        id=fix_run_id,
        suite_version_id=None,
        environment_id=env_id,
        environment=env,
        engine_notes={"variations_workspace_token": "tok-1"},
    )
    command = SimpleNamespace(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        conversation=conv,
        state="queued",
        payload={},
    )
    msg_qs = MagicMock()
    msg_qs.select_related.return_value.filter.return_value.first.return_value = command
    recorded_pending: list[dict] = []

    def _capture_pending(fr, pending_entry):
        recorded_pending.append(pending_entry)
        fr.engine_notes = {
            **(fr.engine_notes or {}),
            "pending_workspace_outdate": pending_entry,
        }

    with (
        patch(
            "simulate.services.agent_fix_variations.HostedHarnessConversationMessage",
            SimpleNamespace(
                no_workspace_objects=msg_qs,
                State=SimpleNamespace(
                    QUEUED="queued", DELIVERED="delivered", FAILED="failed"
                ),
            ),
        ),
        patch.object(
            variations, "_outdate_workspace", side_effect=RuntimeError("db blip")
        ),
        patch.object(
            variations,
            "_record_pending_workspace_outdate",
            side_effect=_capture_pending,
        ),
    ):
        variations.stop_writing(fix_run)

    assert recorded_pending == [
        {
            "conversation_id": str(conv_id),
            "expected_token": "tok-1",
            "retire": True,
        }
    ]

    # Now verify sweep_pending_workspace_outdates retries and clears the marker.
    fix_qs = MagicMock()
    fix_qs.filter.return_value.select_related.return_value.__getitem__.return_value = [
        fix_run
    ]
    conv_qs = MagicMock()
    conv_qs.filter.return_value.first.return_value = conv
    cleared_ids: list = []

    with (
        patch(
            "simulate.services.agent_fix_variations.AgentFixRun",
            SimpleNamespace(no_workspace_objects=fix_qs),
        ),
        patch(
            "simulate.services.agent_fix_variations.HostedHarnessConversation",
            SimpleNamespace(no_workspace_objects=conv_qs),
        ),
        patch.object(
            variations, "_outdate_workspace", return_value=True
        ) as mock_outdate,
        patch.object(
            variations,
            "_mark_workspace_outdated",
            side_effect=lambda fr: cleared_ids.append(fr.id),
        ),
    ):
        retried = variations.sweep_pending_workspace_outdates()

    assert retried == 1
    mock_outdate.assert_called_once_with(env, conv, expected_token="tok-1", retire=True)
    assert cleared_ids == [fix_run_id]


@pytest.mark.unit
def test_repeated_stop_writing_leaves_newer_user_workspace_token_unchanged() -> None:
    fix_run = SimpleNamespace(
        id=uuid.uuid4(),
        suite_version_id=None,
        environment_id=uuid.uuid4(),
        environment=SimpleNamespace(id=uuid.uuid4(), payload={}),
        engine_notes={"variations_workspace_outdated": True},
    )
    with patch.object(variations, "_outdate_workspace") as mock_outdate:
        variations.stop_writing(fix_run)

    mock_outdate.assert_not_called()
