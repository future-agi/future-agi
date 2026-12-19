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
        rotated, new_token = variations._outdate_workspace(
            SimpleNamespace(id=env_id),
            SimpleNamespace(id=conv_id),
            expected_token="epoch-original-token",
            retire=True,
        )

    assert rotated is False
    assert new_token is None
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
        rotated, new_token = variations._outdate_workspace(
            SimpleNamespace(id=env_id),
            SimpleNamespace(id=conv_id),
            expected_token="epoch-original-token",
            retire=True,
        )

    assert rotated is True
    assert isinstance(new_token, str) and new_token != "epoch-original-token"
    stored_token = locked_env.payload["metadata"]["conversation_checkpoints"][
        str(conv_id)
    ]["draft_basis"]["token"]
    assert stored_token == new_token
    locked_env.save.assert_called_once_with(update_fields=["payload", "updated_at"])
    assert len(on_commit_callbacks) == 1


@pytest.mark.unit
def test_land_uses_checkpoint_token_and_stores_rotated_token_for_next_save() -> None:
    conv_id = uuid.uuid4()
    env_id = uuid.uuid4()
    fix_run_id = uuid.uuid4()
    conv = SimpleNamespace(id=conv_id)
    env = SimpleNamespace(id=env_id, payload={})
    fix_run = SimpleNamespace(
        id=fix_run_id,
        state=variations.AgentFixRun.State.RUNNING,
        suite_version_id=None,
        engine_notes={},
    )
    command = SimpleNamespace(id=uuid.uuid4(), payload={"_fix_run_id": str(fix_run_id)})

    fix_qs = MagicMock()
    fix_qs.select_related.return_value.filter.return_value.first.return_value = fix_run
    event_qs = MagicMock()
    event_qs.filter.return_value.exists.return_value = False

    observed_expected: list[str | None] = []
    rotated_tokens = iter(["tok-after-save-1", "tok-after-save-2"])

    def _fake_outdate(_env, _conv, *, expected_token=None, retire=True):
        observed_expected.append(expected_token)
        return True, next(rotated_tokens)

    def _fake_mark(fr, *, new_token=None):
        fr.engine_notes = {
            **(fr.engine_notes or {}),
            "variations_workspace_outdated": True,
            **({"variations_workspace_token": new_token} if new_token else {}),
        }

    with (
        patch(
            "simulate.services.agent_fix_variations.AgentFixRun",
            SimpleNamespace(
                no_workspace_objects=fix_qs,
                State=variations.AgentFixRun.State,
            ),
        ),
        patch(
            "simulate.services.agent_fix_variations.HostedHarnessConversationEvent",
            SimpleNamespace(no_workspace_objects=event_qs),
        ),
        patch.object(variations, "_outdate_workspace", side_effect=_fake_outdate),
        patch.object(variations, "_mark_workspace_outdated", side_effect=_fake_mark),
    ):
        with pytest.raises(variations.HostedHarnessError):
            variations.land(env, conv, b"", command, workspace_token="composed-tok-t2")
        with pytest.raises(variations.HostedHarnessError):
            variations.land(env, conv, b"", command, workspace_token="composed-tok-t2")

    assert observed_expected == ["composed-tok-t2", "tok-after-save-1"]
    assert fix_run.engine_notes["variations_workspace_token"] == "tok-after-save-2"


@pytest.mark.unit
def test_stop_writing_still_fails_delivered_command_and_hands_back_when_already_outdated() -> (
    None
):
    conv_id = uuid.uuid4()
    env_id = uuid.uuid4()
    fix_run_id = uuid.uuid4()
    conv = SimpleNamespace(id=conv_id)
    fix_run = SimpleNamespace(
        id=fix_run_id,
        suite_version_id=None,
        environment_id=env_id,
        environment=SimpleNamespace(id=env_id, payload={}),
        engine_notes={"variations_workspace_outdated": True},
    )
    command = SimpleNamespace(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        conversation=conv,
        state="delivered",
        payload={},
    )
    msg_qs = MagicMock()
    msg_qs.select_related.return_value.filter.return_value.first.return_value = command
    event_qs = MagicMock()
    event_qs.filter.return_value.exists.return_value = False
    on_commit_callbacks: list = []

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
        patch(
            "simulate.services.agent_fix_variations.HostedHarnessConversationEvent",
            SimpleNamespace(no_workspace_objects=event_qs),
        ),
        patch.object(
            variations.transaction,
            "on_commit",
            side_effect=lambda fn: on_commit_callbacks.append(fn),
        ),
        patch.object(variations, "_outdate_workspace") as mock_outdate,
    ):
        variations.stop_writing(fix_run)

    # Already-outdated workspace is untouched, but DELIVERED command is still marked
    # FAILED and _hand_back is still scheduled on commit.
    mock_outdate.assert_not_called()
    msg_qs.filter.return_value.update.assert_called_once()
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
            "pending_workspace_outdate": {**pending_entry, "attempts": 0},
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

    # Now verify sweep_pending_workspace_outdates orders by updated_at, retries, and
    # persists the rotated token.
    fix_qs = MagicMock()
    (
        fix_qs.filter.return_value.order_by.return_value.select_related.return_value.__getitem__.return_value
    ) = [fix_run]
    conv_qs = MagicMock()
    conv_qs.filter.return_value.first.return_value = conv
    marked: list[tuple[uuid.UUID, str | None]] = []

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
            variations, "_outdate_workspace", return_value=(True, "tok-2")
        ) as mock_outdate,
        patch.object(
            variations,
            "_mark_workspace_outdated",
            side_effect=lambda fr, *, new_token=None: marked.append((fr.id, new_token)),
        ),
    ):
        retried = variations.sweep_pending_workspace_outdates()

    assert retried == 1
    fix_qs.filter.return_value.order_by.assert_called_once_with("updated_at")
    mock_outdate.assert_called_once_with(env, conv, expected_token="tok-1", retire=True)
    assert marked == [(fix_run_id, "tok-2")]


@pytest.mark.unit
def test_sweep_pending_workspace_outdates_bounds_attempts_and_gives_up_on_missing_env() -> (
    None
):
    conv = SimpleNamespace(id=uuid.uuid4())
    exhausted_run = SimpleNamespace(
        id=uuid.uuid4(),
        environment=SimpleNamespace(id=uuid.uuid4()),
        engine_notes={
            "pending_workspace_outdate": {
                "conversation_id": str(conv.id),
                "expected_token": "tok-old",
                "attempts": variations._MAX_PENDING_OUTDATE_ATTEMPTS,
            }
        },
    )
    missing_env_run = SimpleNamespace(
        id=uuid.uuid4(),
        environment=SimpleNamespace(id=uuid.uuid4()),
        engine_notes={
            "pending_workspace_outdate": {
                "conversation_id": str(conv.id),
                "expected_token": "tok-missing",
                "attempts": 1,
            }
        },
    )
    fix_qs = MagicMock()
    (
        fix_qs.filter.return_value.order_by.return_value.select_related.return_value.__getitem__.return_value
    ) = [exhausted_run, missing_env_run]
    conv_qs = MagicMock()
    conv_qs.filter.return_value.first.return_value = conv
    cleared: list[uuid.UUID] = []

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
            variations,
            "_outdate_workspace",
            side_effect=variations.HostedHarnessJob.DoesNotExist(),
        ),
        patch.object(
            variations,
            "_clear_pending_workspace_outdate",
            side_effect=lambda fr: cleared.append(fr.id),
        ),
    ):
        retried = variations.sweep_pending_workspace_outdates()

    assert retried == 0
    assert cleared == [exhausted_run.id, missing_env_run.id]
